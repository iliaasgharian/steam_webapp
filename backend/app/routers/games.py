"""
Public endpoints for browsing and searching games.
"""

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import or_
from datetime import datetime, timedelta
from app.models.price_snapshot import PriceSnapshot

from app.database import get_db
from app.models.game import Game
from app.models.genre import Genre
from app.models.category import Category
from app.models.player_snapshot import PlayerSnapshot
from app.schemas.game import (
    GameListResponse, GameListItem, GameDetail, PlayerHistoryResponse, PlayerSnapshotOut,
    PriceHistoryResponse, PriceSnapshotOut,
)

router = APIRouter(prefix="/api/games", tags=["games"])

# Supported `range` query values -> lookback window ("all" = no cutoff).
_RANGE_WINDOWS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}


def _range_cutoff(range_value: str) -> Optional[datetime]:
    """UTC cutoff for a `range` param, or None for "all"/unknown."""
    window = _RANGE_WINDOWS.get(range_value)
    if window is None:
        return None
    return datetime.utcnow() - window


def _game_to_detail(game: Game) -> GameDetail:
    return GameDetail(
        appid=game.appid,
        name=game.name,
        type=game.type,
        is_free=game.is_free,
        short_description=game.short_description,
        detailed_description=game.detailed_description,
        header_image=game.header_image,
        release_date=game.release_date,
        is_released=game.is_released,
        price_initial=game.price_initial,
        price_final=game.price_final,
        discount_percent=game.discount_percent,
        currency=game.currency,
        metacritic_score=game.metacritic_score,
        positive_reviews=game.positive_reviews,
        negative_reviews=game.negative_reviews,
        genres=[g.description for g in game.genres],
        categories=[c.description for c in game.categories],
        developers=[d.name for d in game.developers],
        publishers=[p.name for p in game.publishers],
        screenshots=json.loads(game.screenshots) if game.screenshots else [],
        movies=json.loads(game.movies) if game.movies else [],
    )


@router.get("", response_model=GameListResponse)
def list_games(
    q: Optional[str] = Query(None, description="Search by game name"),
    genre: Optional[str] = Query(None, description="Filter by genre name"),
    category: Optional[str] = Query(None, description="Filter by category name"),
    min_price: Optional[int] = Query(None, ge=0),
    max_price: Optional[int] = Query(None, ge=0),
    platform: Optional[str] = Query(None, pattern="^(windows|mac|linux)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(Game)

    if q:
        query = query.filter(Game.name.ilike(f"%{q}%"))
    if genre:
        query = query.join(Game.genres).filter(Genre.description.ilike(genre))
    if category:
        query = query.join(Game.categories).filter(Category.description.ilike(category))
    if min_price is not None:
        query = query.filter(Game.price_final >= min_price)
    if max_price is not None:
        query = query.filter(Game.price_final <= max_price)
    if platform:
        column = {"windows": Game.platforms_windows, "mac": Game.platforms_mac, "linux": Game.platforms_linux}[platform]
        query = query.filter(column.is_(True))

    total = query.count()
    games = query.offset((page - 1) * page_size).limit(page_size).all()

    results = [
        GameListItem(
            appid=g.appid,
            name=g.name,
            header_image=g.header_image,
            price_final=g.price_final,
            is_free=g.is_free,
            genres=[genre.description for genre in g.genres],
        )
        for g in games
    ]
    return GameListResponse(total=total, page=page, page_size=page_size, results=results)


@router.get("/{appid}", response_model=GameDetail)
def get_game(appid: int, db: Session = Depends(get_db)):
    game = db.query(Game).filter(Game.appid == appid).first()
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return _game_to_detail(game)


@router.get("/{appid}/players", response_model=PlayerHistoryResponse)
def get_player_history(
    appid: int,
    range: str = Query("24h", pattern="^(24h|7d|30d|all)$"),
    db: Session = Depends(get_db),
):
    game = db.query(Game).filter(Game.appid == appid).first()
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    query = db.query(PlayerSnapshot).filter(PlayerSnapshot.game_id == game.id)
    cutoff = _range_cutoff(range)
    if cutoff is not None:
        query = query.filter(PlayerSnapshot.recorded_at >= cutoff)
    snapshots = query.order_by(PlayerSnapshot.recorded_at.asc()).all()

    return PlayerHistoryResponse(
        appid=appid,
        range=range,
        data=[PlayerSnapshotOut(recorded_at=s.recorded_at, player_count=s.player_count) for s in snapshots],
    )


@router.get("/{appid}/price-history", response_model=PriceHistoryResponse)
def get_price_history(
    appid: int,
    range: str = Query("30d", pattern="^(24h|7d|30d|all)$"),
    country: Optional[str] = Query(
        None, min_length=2, max_length=2, description="Store country code, e.g. us, de"
    ),
    db: Session = Depends(get_db),
):
    """Historical price snapshots for a game, newest data returned ascending.

    `country` filters to one store region (e.g. `us`, `de`); omit it for the
    primary region's history mixed with any other tracked regions.
    """
    game = db.query(Game).filter(Game.appid == appid).first()
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    query = db.query(PriceSnapshot).filter(PriceSnapshot.game_id == game.id)
    if country:
        query = query.filter(PriceSnapshot.country == country.lower())
    cutoff = _range_cutoff(range)
    if cutoff is not None:
        query = query.filter(PriceSnapshot.recorded_at >= cutoff)
    snapshots = query.order_by(PriceSnapshot.recorded_at.asc()).all()

    return PriceHistoryResponse(
        appid=appid,
        range=range,
        country=country.lower() if country else None,
        data=[
            PriceSnapshotOut(
                recorded_at=s.recorded_at,
                price_initial=s.price_initial,
                price_final=s.price_final,
                discount_percent=s.discount_percent,
                currency=s.currency,
                country=s.country,
            )
            for s in snapshots
        ],
    )
