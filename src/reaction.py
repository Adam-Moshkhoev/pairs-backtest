"""Реакция альткоинов на резкое движение BTC при разной задержке входа.

Запуск: python -m src.reaction
"""
import numpy as np
import polars as pl
from numba import njit

import config

MS_PER_DAY = 86_400_000
WINDOW_MS = 200                                   # за сколько мс смотрим движение BTC
THRESHOLD_BPS = 5.0                               # какое движение BTC считаем резким
COOLDOWN_MS = 30_000                              # пауза между сигналами
LATENCIES = [0, 10, 20, 50, 100, 200, 500, 1000]  # задержка входа, мс
HOLDS = [1_000, 5_000, 30_000]                    # сколько держим позицию, мс
MAIN_LATENCY, MAIN_HOLD = 50, 5_000               # главный вариант из предрегистрации


def load(symbol: str) -> tuple[np.ndarray, np.ndarray]:
    """Сделки монеты за месяц → время и цена."""
    path = config.PROCESSED_DIR / "aggTrades" / f"{symbol}-aggTrades-{config.LEADLAG_MONTH}.parquet"
    df = pl.read_parquet(path, columns=["time", "price"])
    return df["time"].to_numpy(), df["price"].to_numpy()


@njit
def find_signals(t, p, window, threshold, cooldown):
    """Моменты, когда BTC за window мс сдвинулся на threshold б.п. и больше."""
    times, sides = [], []
    j, last = 0, t[0]
    for i in range(1, len(t)):
        while j + 1 < i and t[j + 1] <= t[i] - window:    # последняя сделка до начала окна
            j += 1
        if t[j] > t[i] - window or t[i] - last < cooldown:
            continue
        move = (p[i] / p[j] - 1) * 10_000
        if abs(move) >= threshold:
            times.append(t[i])
            sides.append(1 if move > 0 else -1)
            last = t[i]
    return np.array(times), np.array(sides)


def trade_returns(sig_t, side, t, p, latency, hold) -> np.ndarray:
    """Доход каждой сделки в б.п. до издержек."""
    enter = np.searchsorted(t, sig_t + latency, side="right")          # первая сделка после задержки
    leave = np.searchsorted(t, sig_t + latency + hold, side="right")   # первая сделка после удержания
    ok = leave < len(t)
    out = np.full(len(sig_t), np.nan)
    out[ok] = side[ok] * (p[leave[ok]] / p[enter[ok]] - 1) * 10_000
    return out


def mean_and_t(r: np.ndarray, day: np.ndarray) -> tuple[float, float]:
    """Средний доход и t-статистика с группировкой по дням."""
    ok = ~np.isnan(r)
    r, day = r[ok], day[ok]
    mean = r.mean()
    _, idx = np.unique(day, return_inverse=True)
    by_day = np.bincount(idx, weights=r - mean)           # сделки одного дня зависимы: складываем
    n = len(by_day)
    se = np.sqrt(np.sum(by_day ** 2) * n / (n - 1)) / len(r)
    return mean, mean / se


def run() -> pl.DataFrame:
    """Все монеты × задержки × удержания → таблица."""
    sig_t, side = find_signals(*load(config.LEADER), WINDOW_MS, THRESHOLD_BPS, COOLDOWN_MS)
    day = sig_t // MS_PER_DAY
    print(f"Сигналов BTC: {len(sig_t)}, дней с сигналами: {len(np.unique(day))}")
    rows = []
    for symbol in config.FOLLOWERS:
        t, p = load(symbol)
        for hold in HOLDS:
            for latency in LATENCIES:
                mean, tstat = mean_and_t(trade_returns(sig_t, side, t, p, latency, hold), day)
                rows.append({"symbol": symbol, "hold": hold, "latency": latency,
                             "mean_bps": mean, "t": tstat})
    return pl.DataFrame(rows)


def report(df: pl.DataFrame) -> None:
    """Напечатать таблицы и проверку правил."""
    cost = {k: 2 * (v["taker"] + config.SLIPPAGE_BPS) for k, v in config.FEE_TIER_BPS.items()}
    print("Издержки на вход и выход, б.п.: " + ", ".join(f"{k} {c:.1f}" for k, c in cost.items()))
    signal = profit = 0
    for symbol in config.FOLLOWERS:
        d = df.filter(pl.col("symbol") == symbol)
        print(f"\n{symbol}: средний доход до издержек, б.п. (в скобках t)")
        print("  задержка, мс" + "".join(f"{x:>14}" for x in LATENCIES))
        for hold in HOLDS:
            h = d.filter(pl.col("hold") == hold)
            cells = "".join(f"{f'{m:.2f} ({t:.1f})':>14}" for m, t in zip(h["mean_bps"], h["t"]))
            print(f"  держим {hold // 1000:>2} с " + cells)
        main = d.filter((pl.col("hold") == MAIN_HOLD) & (pl.col("latency") == MAIN_LATENCY)).row(0, named=True)
        a = main["mean_bps"] > 0 and main["t"] > 3
        b = a and main["mean_bps"] > cost["vip7"]
        signal, profit = signal + a, profit + b
        print(f"  главный вариант: эффект {'есть' if a else 'нет'}, "
              f"больше издержек VIP-7: {'да' if b else 'нет'}")
    print(f"\nИтог: эффект есть у {signal} монет, прибыль после издержек у {profit} "
          f"из {len(config.FOLLOWERS)} (нужно минимум 3)")


if __name__ == "__main__":
    result = run()
    out = config.ROOT / "reports" / f"reaction_{config.LEADLAG_MONTH}.parquet"
    out.parent.mkdir(exist_ok=True)
    result.write_parquet(out)
    report(result)