"""Измерение лага: идут ли альткоины за BTC и на сколько миллисекунд.

Запуск: python -m src.leadlag
"""
import numpy as np
import polars as pl
from numba import njit

import config

MS_PER_DAY = 86_400_000
_POS = [10, 20, 50, 100, 200, 300, 500, 1000, 2000, 5000]      # лаги в мс
LAGS = np.array([-x for x in reversed(_POS)] + [0] + _POS)     # минус: альткоин раньше BTC


def load_day(symbol: str, day: int) -> tuple[np.ndarray, np.ndarray]:
    """Сделки одной монеты за один день → время и log(цена)."""
    path = config.PROCESSED_DIR / "aggTrades" / f"{symbol}-aggTrades-{config.LEADLAG_MONTH}.parquet"
    df = (
        pl.scan_parquet(path)
        .filter(pl.col("time") // MS_PER_DAY == day)
        .select("time", "price")
        .collect()
    )
    t, p = df["time"].to_numpy(), df["price"].to_numpy()
    last = np.append(t[1:] != t[:-1], True)        # несколько сделок в одну мс → берём последнюю
    return t[last], np.log(p[last])


@njit
def _cross(tx, x, ty, y, lag):
    """Сумма произведений: движение BTC × движение альткоина через lag мс."""
    lo, hi, total = 0, 0, 0.0
    m = len(ty)
    for i in range(1, len(tx)):
        a, b = tx[i - 1] + lag, tx[i] + lag        # когда BTC двигался, сдвинуто на lag
        while lo + 1 < m and ty[lo + 1] <= a:      # последняя сделка альткоина до начала
            lo += 1
        while hi < m - 1 and ty[hi] < b:           # первая сделка альткоина после конца
            hi += 1
        if ty[lo] <= a and ty[hi] >= b:
            total += (x[i] - x[i - 1]) * (y[hi] - y[lo])
    return total


def correlations(tx, x, ty, y, lags=LAGS) -> np.ndarray:
    """Корреляция Hayashi–Yoshida для каждого лага."""
    norm = np.sqrt(np.sum(np.diff(x) ** 2) * np.sum(np.diff(y) ** 2))
    return np.array([_cross(tx, x, ty, y, lag) for lag in lags]) / norm


def lead_ratio(corr: np.ndarray, lags=LAGS) -> float:
    """LLR: больше 1 — BTC впереди, меньше 1 — впереди альткоин."""
    return np.sum(corr[lags > 0] ** 2) / np.sum(corr[lags < 0] ** 2)


def run() -> pl.DataFrame:
    """Все альткоины × все дни месяца → таблица корреляций."""
    path = config.PROCESSED_DIR / "aggTrades" / f"{config.LEADER}-aggTrades-{config.LEADLAG_MONTH}.parquet"
    first, last = (
        pl.scan_parquet(path)
        .select(a=pl.col("time").min() // MS_PER_DAY, b=pl.col("time").max() // MS_PER_DAY)
        .collect().row(0)
    )
    rows = []
    for day in range(first, last + 1):
        tx, x = load_day(config.LEADER, day)
        for symbol in config.FOLLOWERS:
            ty, y = load_day(symbol, day)
            corr = correlations(tx, x, ty, y)
            rows.append({"symbol": symbol, "day": day - first + 1, "llr": lead_ratio(corr),
                         "best_lag": int(LAGS[np.argmax(corr)]),
                         **{f"c{lag}": c for lag, c in zip(LAGS, corr)}})
        print(f"день {day - first + 1} из {last - first + 1}")
    return pl.DataFrame(rows)


def report(df: pl.DataFrame) -> None:
    """Итог по каждой монете."""
    for symbol in config.FOLLOWERS:
        d = df.filter(pl.col("symbol") == symbol)
        days = (d["llr"] > 1).sum()
        print(f"\n{symbol}: LLR = {d['llr'].median():.2f}, BTC впереди в {days} из {d.height} дней, "
              f"лучший лаг = {d['best_lag'].median():.0f} мс")
        print("   корреляция по лагам: " +
              ", ".join(f"{lag}: {d[f'c{lag}'].mean():.3f}" for lag in LAGS if abs(lag) <= 1000))


if __name__ == "__main__":
    result = run()
    out = config.ROOT / "reports" / "leadlag_2025-03.parquet"
    out.parent.mkdir(exist_ok=True)
    result.write_parquet(out)
    report(result)