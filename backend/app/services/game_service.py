"""
Business logic for turning a raw Steam appdetails payload into a catalog
Game row and upserting it by appid.

Shared by the fetch-all and update-new-games scripts so both produce the
same end state.
"""

import json
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models.category import Category
from app.models.company import Company
from app.models.game import Game
from app.models.genre import Genre


def _as_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _clean_str(value, default=None):
    if value is None:
        return default
    value = str(value).strip()
    return value or default


def _string_list(details: dict, key: str) -> list[str]:
    """Extract a list of human-readable strings from a details key (genres/categories)."""
    values: list[str] = []
    for item in details.get(key) or []:
        if isinstance(item, dict):
            value = item.get("description") or item.get("name")
        else:
            value = item
        value = _clean_str(value)
        if value and value not in values:
            values.append(value)
    return values


def _screenshot_urls(details: dict, key: str) -> list[str]:
    """Extract screenshot/movie URLs from a details key (list of dicts with a url/link, or plain strings)."""
    urls: list[str] = []
    for item in details.get(key) or []:
        if isinstance(item, dict):
            url = item.get("url") or item.get("link") or item.get("image")
        else:
            url = item
        url = _clean_str(url)
        if url and url not in urls:
            urls.append(url)
    return urls


def _extract_price(details: dict) -> tuple[int, int, int, str]:
    """Return (price_initial, price_final, discount_percent, currency) in cents."""
    price_overview = details.get("price_overview") or {}
    is_free = bool(details.get("is_free"))
    initial = _as_int(price_overview.get("initial_price"), _as_int(price_overview.get("initial"), 0)) or 0
    final = _as_int(price_overview.get("final_price"), _as_int(price_overview.get("final"), 0)) or 0
    discount = _as_int(price_overview.get("discount_percent"), 0) or 0
    currency = _clean_str(price_overview.get("currency"), "USD") or "USD"
    if is_free:
        initial = final = discount = 0
    return int(initial), int(final), int(discount), str(currency)


def _normalize_entries(details: dict, key: str, value_key: str) -> list[dict]:
    """Normalize a details list (dicts with id+value, or plain values) into {id?, [value_key]: str}."""
    entries: list[dict] = []
    for item in details.get(key) or []:
        if isinstance(item, dict):
            entry = {"id": item.get("id"), value_key: item.get(value_key) or item.get("name") or item.get("description")}
        else:
            entry = {value_key: item}
        value = _clean_str(entry.get(value_key))
        if not value:
            continue
        entry[value_key] = value
        entries.append(entry)
    return entries


def _ensure_genres(db: Session, entries: list[dict]) -> list[Genre]:
    genres: list[Genre] = []
    for entry in entries:
        description = entry.get("description")
        genre = db.query(Genre).filter(Genre.description == description).first()
        if genre is None:
            genre = Genre(steam_genre_id=_as_int(entry.get("id")), description=description)
            db.add(genre)
            db.flush()
        genres.append(genre)
    return genres


def _ensure_categories(db: Session, entries: list[dict]) -> list[Category]:
    categories: list[Category] = []
    for entry in entries:
        description = entry.get("description")
        category = db.query(Category).filter(Category.description == description).first()
        if category is None:
            category = Category(steam_category_id=_as_int(entry.get("id")), description=description)
            db.add(category)
            db.flush()
        categories.append(category)
    return categories


def _ensure_companies(db: Session, entries: list[dict]) -> list[Company]:
    companies: list[Company] = []
    for entry in entries:
        name = entry.get("name")
        company = db.query(Company).filter(Company.name == name).first()
        if company is None:
            company = Company(name=name)
            db.add(company)
            db.flush()
        companies.append(company)
    return companies


def game_payload(appid: int, details: dict) -> dict:
    """
    Map a raw Steam appdetails payload to the column values of a Game row.
    Screenshots/movies are stored JSON-encoded (Text columns), like everywhere
    else in the codebase.
    """
    price_initial, price_final, discount_percent, currency = _extract_price(details)
    platforms = details.get("platforms") or {}
    pc_requirements = details.get("pc_requirements") or {}
    metacritic = details.get("metacritic") or {}
    reviews = details.get("reviews") if isinstance(details.get("reviews"), dict) else {}

    positive_reviews = _as_int(
        reviews.get("positive") or reviews.get("total_positive") or details.get("positive_reviews") or details.get("total_positive")
    )
    negative_reviews = _as_int(
        reviews.get("negative") or reviews.get("total_negative") or details.get("negative_reviews") or details.get("total_negative")
    )

    return {
        "appid": int(appid),
        "name": _clean_str(details.get("name")) or f"Steam App {int(appid)}",
        "type": _clean_str(details.get("type")),
        "is_free": bool(details.get("is_free")),
        "short_description": _clean_str(details.get("short_description")),
        "detailed_description": _clean_str(details.get("detailed_description")),
        "header_image": _clean_str(details.get("header_image")),
        "release_date": _clean_str(details.get("release_date")),
        "is_released": bool(details.get("is_released", True)),
        "price_initial": price_initial,
        "price_final": price_final,
        "discount_percent": discount_percent,
        "currency": currency,
        "platforms_windows": bool(platforms.get("windows")),
        "platforms_mac": bool(platforms.get("mac")),
        "platforms_linux": bool(platforms.get("linux")),
        "metacritic_score": _as_int(metacritic.get("score")),
        "positive_reviews": positive_reviews,
        "negative_reviews": negative_reviews,
        "pc_requirements_min": _clean_str(pc_requirements.get("minimum") if isinstance(pc_requirements, dict) else pc_requirements),
        "pc_requirements_rec": _clean_str(pc_requirements.get("recommended") if isinstance(pc_requirements, dict) else pc_requirements),
        "screenshots": json.dumps(_screenshot_urls(details, "screenshots")),
        "movies": json.dumps(_screenshot_urls(details, "movies")),
    }


def upsert_game(db: Session, appid: int, details: dict) -> Optional[Game]:
    """
    Insert a new Game row for the appid, or update the existing one.
    Also refreshes the genres / categories / developer-publisher links.
    Returns the stored Game, or None if the details payload was unusable.
    """
    data = game_payload(appid, details)
    existing = db.query(Game).filter(Game.appid == appid).first()
    game = Game(**data) if existing is None else existing
    for key, value in data.items():
        setattr(game, key, value)

    game.last_fetched_at = datetime.utcnow()
    game.fetch_success = True
    db.add(game)

    game.genres = _ensure_genres(db, _normalize_entries(details, "genres", "description"))
    game.categories = _ensure_categories(db, _normalize_entries(details, "categories", "description"))
    game.developers = _ensure_companies(db, _normalize_entries(details, "developers", "name"))
    game.publishers = _ensure_companies(db, _normalize_entries(details, "publishers", "name"))

    db.commit()
    db.refresh(game)
    return game
