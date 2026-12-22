"""Record current player counts and current Steam prices for every known game.

Run periodically (e.g. every 15 minutes) with:
    python -m app.scripts.record_snapshots

Design (see PHASE plan / config knobs):
    - Uses the shared SteamClient, so every probe gets retries, 429/Retry-After
      handling and pacing instead of a bare requests call.
    - Rotation: games with the oldest store probe (or none) are processed
      first — least-recently-probed via last_fetched_at, with the least-
      recently-snapshot time as tiebreaker — and each pass is capped at
      SNAPSHOT_MAX_GAMES_PER_PASS, so a large catalog is covered over
      several intervals instead of overrunning one window. The store-probe
      LRU is what keeps store-less rows (success: false) from hogging the
      head of the queue and stalling hydration at catalog scale.
    - Progressive hydration: a row that is not yet store-verified
      (fetch_success falsy, e.g. seeded from the upstream catalog) is fully
      hydrated through upsert_game on the first primary-country FOUND probe.
      Hydration reuses the SAME appdetails request as the price probe —
      zero additional requests or pacing pressure. Store data stays
      authoritative; already-verified rows are never re-hydrated here.
    - Only active games (is_active) of snapshotted types are considered
      (SNAPSHOT_GAME_TYPES; rows with an unknown/NULL type are always
      included — they are most likely games).
    - Prices: one probe per configured country (STEAM_STORE_PRIMARY_CC first,
      then STEAM_STORE_CC_EXTRA). A PriceSnapshot row is written only when the
      value for that country changed; the primary country also refreshes the
      displayed games.price_* columns.
    - Free games without a price_overview get a one-off (0, 0, 0) baseline;
      paid games without a price_overview are skipped for that pass (no
      invented prices, games.* left untouched).
    - Store-missing appids (success: false) and transient API errors are
      counted and never abort the pass. A transient error changes no game
      state at all (it is simply retried later); NOT_AVAILABLE only bumps
      the probe timestamp so the row rotates to the back of the queue.
      Neither outcome ever deactivates, rejects or deletes a game —
      is_active and every PICS lifecycle field are written only by PICS.
"""

import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import (
    SNAPSHOT_GAME_TYPES,
    SNAPSHOT_MAX_GAMES_PER_PASS,
    STEAM_STORE_CC_EXTRA,
    STEAM_STORE_PRIMARY_CC,
)
from app.database import SessionLocal
from app.models.game import Game
from app.models.player_snapshot import PlayerSnapshot
from app.models.price_snapshot import PriceSnapshot
from app.services.game_service import _extract_price, upsert_game
from app.services.steam_client import AppDetailsOutcome, SteamClient

logger = logging.getLogger(__name__)

# Persist every N processed games so a crash loses at most one batch (the
# rotation order means dropped work is simply redone on the next pass).
COMMIT_EVERY = 50

_EPOCH = datetime(1970, 1, 1)


def _rotation_query(db: Session, cap: int):
    """Games to process this pass: least-recently store-probed first, capped.

    Ordering:
        1. last_fetched_at (coalesced to epoch) — the store-probe LRU. Every
           successful or store-missing probe bumps it, so rows that cannot
           produce a player snapshot (store-less appids) rotate to the back
           instead of permanently occupying the head of the queue.
        2. last player-snapshot time — least-recently-snapshot first (the
           original rotation key, now the tiebreaker).
        3. Game.id — deterministic final tiebreak.
    """
    last_player = (
        db.query(
            PlayerSnapshot.game_id.label("game_id"),
            func.max(PlayerSnapshot.recorded_at).label("last_recorded_at"),
        )
        .group_by(PlayerSnapshot.game_id)
        .subquery()
    )
    last_at = func.coalesce(last_player.c.last_recorded_at, _EPOCH)
    probe_at = func.coalesce(Game.last_fetched_at, _EPOCH)
    return (
        db.query(Game, last_at.label("last_recorded_at"))
        .outerjoin(last_player, last_player.c.game_id == Game.id)
        .filter(
            Game.appid.isnot(None),
            Game.is_active.is_(True),
            # NULL type = unknown (e.g. PICS-only rows): assume game.
            or_(Game.type.is_(None), Game.type.in_(SNAPSHOT_GAME_TYPES)),
        )
        .order_by(probe_at.asc(), last_at.asc(), Game.id.asc())
        .limit(cap)
        .all()
    )


def _record_price(
    db: Session,
    game: Game,
    details: dict,
    cc: str,
    now: datetime,
    stats: dict,
) -> None:
    price_overview = details.get("price_overview")
    is_free = bool(details.get("is_free"))

    if price_overview:
        initial, final, discount, currency = _extract_price(details)
    elif is_free:
        # Free games often have no price_overview at all: record a one-off
        # zero baseline so their history shows "free" instead of a gap.
        initial = final = discount = 0
        currency = None
    else:
        # Paid but unpriced in this region (not yet on sale / region oddity):
        # don't invent a price and don't touch the displayed games.* columns.
        stats["price_skipped"] += 1
        return

    previous = (
        db.query(PriceSnapshot)
        .filter(PriceSnapshot.game_id == game.id, PriceSnapshot.country == cc)
        .order_by(PriceSnapshot.recorded_at.desc())
        .first()
    )
    current = (initial, final, discount, currency)
    if previous is None or (
        previous.price_initial,
        previous.price_final,
        previous.discount_percent,
        previous.currency,
    ) != current:
        db.add(
            PriceSnapshot(
                game_id=game.id,
                price_initial=initial,
                price_final=final,
                discount_percent=discount,
                currency=currency,
                country=cc,
                recorded_at=now,
            )
        )
        stats["prices"] += 1

    # Only the primary region feeds the catalog's displayed price.
    if cc == STEAM_STORE_PRIMARY_CC and price_overview:
        game.price_initial = initial
        game.price_final = final
        game.discount_percent = discount
        game.currency = currency or "USD"


def _process_game(
    db: Session, client: SteamClient, game: Game, countries: list[str], stats: dict
) -> None:
    now = datetime.utcnow()
    primary_cc = countries[0]

    count = client.get_current_player_count(game.appid)
    if count is not None:
        db.add(PlayerSnapshot(game_id=game.id, player_count=count, recorded_at=now))
        stats["players"] += 1

    for cc in countries:
        outcome, details = client.fetch_app_details(game.appid, cc=cc)
        if outcome is AppDetailsOutcome.NOT_AVAILABLE:
            # No store page: rotate this row to the back of the queue so it
            # cannot hog the pass head. No rejection, no deactivation —
            # fetch_success and is_active are left exactly as they were.
            stats["not_available"] += 1
            game.last_fetched_at = now
            continue
        if outcome is AppDetailsOutcome.TRANSIENT_ERROR:
            # Transient failure: change NOTHING (no state, no timestamp) so
            # the row stays near the head and is retried on a later pass.
            # Never deactivates or permanently rejects the game.
            stats["transient"] += 1
            continue

        # FOUND — primary country drives catalog hydration + display price.
        if cc == primary_cc:
            if not bool(game.fetch_success) and details and details.get("name"):
                # Progressive hydration: this row is not yet store-verified
                # (e.g. seeded from the upstream catalog). Same request as
                # the price probe — upsert_game commits and refreshes.
                hydrated = upsert_game(db, game.appid, details)
                if hydrated is not None:
                    game = hydrated
                    stats["hydrated"] += 1
            else:
                # Verified row: record the probe for rotation LRU only —
                # never overwrite existing store-derived data here.
                game.last_fetched_at = now
        _record_price(db, game, details or {}, cc, now, stats)


def main(
    client: Optional[SteamClient] = None,
    db: Optional[Session] = None,
    max_games: Optional[int] = None,
) -> dict:
    """One snapshot pass. Returns a stats dict (also logged for the scheduler)."""
    owns_client = client is None
    owns_db = db is None
    client = client or SteamClient()
    db = db or SessionLocal()

    stats = {
        "games": 0,
        "players": 0,
        "prices": 0,
        "hydrated": 0,
        "not_available": 0,
        "transient": 0,
        "price_skipped": 0,
        "exceptions": 0,
    }

    try:
        cap = max_games or SNAPSHOT_MAX_GAMES_PER_PASS
        countries = [
            cc.lower()
            for cc in dict.fromkeys([STEAM_STORE_PRIMARY_CC, *STEAM_STORE_CC_EXTRA])
        ]
        games = _rotation_query(db, cap)
        since_commit = 0

        for game_row in games:
            game = game_row[0]
            stats["games"] += 1
            try:
                _process_game(db, client, game, countries, stats)
            except Exception:  # noqa: BLE001 - one bad game must not kill the pass
                stats["exceptions"] += 1
                logger.exception("Snapshot failed for appid %s", game.appid)
                db.rollback()
            since_commit += 1
            if since_commit >= COMMIT_EVERY:
                db.commit()
                since_commit = 0

        db.commit()
        logger.info(
            "Snapshot pass: %(games)d games, %(players)d players, %(prices)d prices, "
            "%(hydrated)d hydrated, %(not_available)d store-missing, "
            "%(transient)d transient errors, %(price_skipped)d unpriced, "
            "%(exceptions)d exceptions",
            stats,
        )
        return stats
    finally:
        if owns_db:
            db.close()
        if owns_client:
            client.close()


if __name__ == "__main__":
    main()
