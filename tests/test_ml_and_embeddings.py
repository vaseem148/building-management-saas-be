import math
import random
from datetime import UTC, date, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from app.ai.embeddings import EMBEDDING_DIM, HashEmbedder, cosine, normalize_text
from app.ml.forecast import forecast_weekly, week_start, weekly_counts
from app.ml.recurring import FaultRecord, detect_recurring, is_recurring


def _seasonal_history(weeks: int, seed: int = 7) -> list[tuple[date, int]]:
    rng = random.Random(seed)
    start = week_start(date(2023, 1, 2))
    history = []
    for index in range(weeks):
        day = start + timedelta(weeks=index)
        summer = 1.0 + 0.8 * math.sin(2 * math.pi * (day.timetuple().tm_yday - 100) / 365)
        history.append((day, max(0, round(10 * summer + rng.gauss(0, 1.5)))))
    return history


def test_holt_winters_forecast_with_band_and_summer_peak() -> None:
    result = forecast_weekly(_seasonal_history(156), horizon=26)
    assert result.method == "holt_winters"
    assert len(result.points) == 26
    for point in result.points:
        assert 0 <= point.lower <= point.mean <= point.upper
    peak = max(result.points, key=lambda p: p.mean)
    assert 5 <= peak.week_start.month <= 9  # summer AC season


def test_short_histories_degrade_gracefully() -> None:
    assert forecast_weekly(_seasonal_history(20), horizon=4).method == "holt"
    assert forecast_weekly(_seasonal_history(3), horizon=4).method == "mean"


def test_weekly_counts_fill_missing_weeks() -> None:
    stamps = [datetime(2026, 3, 2, 9, tzinfo=UTC), datetime(2026, 3, 3, 9, tzinfo=UTC)]
    counts = weekly_counts(stamps, start=date(2026, 3, 2), end=date(2026, 3, 22))
    assert [c for _, c in counts] == [2, 0, 0]


def test_recurring_faults_need_three_in_sixty_days() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)

    def record(asset: str, days_ago: int, category: str = "lift") -> FaultRecord:
        return FaultRecord(f"{asset}-{days_ago}", asset, category, now - timedelta(days=days_ago))

    records = [
        record("lift-b", 2),
        record("lift-b", 20),
        record("lift-b", 55),
        record("lift-a", 3),
        record("lift-a", 9),
    ]
    records += [record("unit-7", 1), record("unit-7", 70), record("unit-7", 90)]  # only one inside the window
    groups = detect_recurring(records, now=now)
    assert [(g.asset_key, g.count) for g in groups] == [("lift-b", 3)]
    assert is_recurring(2)
    assert not is_recurring(1)


async def test_hash_embedder_finds_paraphrases_but_not_unrelated_faults() -> None:
    embedder = HashEmbedder()
    lift_a, lift_b, other = await embedder.embed(
        [
            "lift Lift B: The elevator B is not working, it is stuck between floors",
            "lift Lift B: Lift B stuck between floors again, not working",
            "electrical Lobby: The lobby chandelier lights are flickering all evening",
        ]
    )
    assert len(lift_a) == EMBEDDING_DIM
    assert cosine(lift_a, lift_b) >= embedder.duplicate_threshold
    assert cosine(lift_a, other) < embedder.duplicate_threshold


@given(st.text(min_size=1, max_size=200))
def test_hash_embeddings_are_unit_length_or_zero(text: str) -> None:
    vector = HashEmbedder().embed_one(text)
    norm = math.sqrt(sum(v * v for v in vector))
    assert norm == 0 or abs(norm - 1) < 1e-6


def test_arabic_normalisation_ignores_diacritics_and_letter_variants() -> None:
    assert normalize_text("المُكَيِّف") == normalize_text("المكيف")
    assert normalize_text("ＬＩＦＴ B") == "lift b"
    assert normalize_text("إصلاح") == normalize_text("اصلاح")
