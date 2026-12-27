"""Проверка BTC 20+ на трёх новых месяцах. Правила: PREREGISTRATION_BIGMOVES.md.

Запуск: python -m src.big_moves
"""
from datetime import datetime, timezone

import numpy as np

import config
from src.reaction import (COOLDOWN_MS, MAIN_HOLD, MAIN_LATENCY, MS_PER_DAY, WINDOW_MS,
                          find_signals, load, mean_and_t, trade_returns)

MONTHS = ["2025-05", "2025-06", "2025-07"]
THRESHOLD = 20.0                          # движение BTC за 200 мс, б.п.
MIN_SIGNALS = 100                         # меньше: данных не хватает для вывода
FEE = config.FEE_TIER_BPS["vip7"]["taker"]
COST = 2 * (FEE + config.SLIPPAGE_BPS)


def one_month(month: str) -> tuple[np.ndarray, np.ndarray]:
    """Доход каждого сигнала до издержек (среднее по 5 монетам) и его день."""
    config.LEADLAG_MONTH = month          # load() читает месяц отсюда
    btc_t, btc_p = load(config.LEADER)
    first, last = (datetime.fromtimestamp(x / 1000, timezone.utc).date()
                   for x in (btc_t[0], btc_t[-1]))
    if not str(first) == f"{month}-01" or not str(last).startswith(month):
        raise SystemExit(f"Ждали {month}, а в файле данные {first} – {last}")
    sig_t, side = find_signals(btc_t, btc_p, WINDOW_MS, THRESHOLD, COOLDOWN_MS)
    print(f"{month}: данные {first} – {last}, сигналов {len(sig_t)}")
    if len(sig_t) == 0:
        return np.array([]), np.array([], dtype=np.int64)
    r = np.mean([trade_returns(sig_t, side, *load(s), MAIN_LATENCY, MAIN_HOLD)
                 for s in config.FOLLOWERS], axis=0)
    ok = ~np.isnan(r)
    return r[ok], sig_t[ok] // MS_PER_DAY


def main() -> None:
    parts = {m: one_month(m) for m in MONTHS}
    r = np.concatenate([x[0] for x in parts.values()])
    day = np.concatenate([x[1] for x in parts.values()])
    days = np.unique(day)
    if len(days) < 3:
        raise SystemExit("Сигналы меньше чем в трёх днях: считать нечего")
    net = r - COST
    mean, t = mean_and_t(net, day)
    total = np.array([net[day == d].sum() for d in days])
    without_best = net[day != days[np.argmax(total)]].mean()

    print(f"\nПо месяцам, после издержек {COST:.1f} б.п.:")
    for m, (x, _) in parts.items():
        print(f"  {m}: " + (f"{x.mean() - COST:.2f} б.п., сигналов {len(x)}" if len(x) else "нет сигналов"))
    print(f"\nВсе месяцы: сигналов {len(r)}, дней {len(days)}, прибыльных дней {(total > 0).sum()}")
    print(f"  до издержек:      {r.mean():.2f} б.п.")
    print(f"  после издержек:   {mean:.2f} б.п., t = {t:.1f}")
    print(f"  без лучшего дня:  {without_best:.2f} б.п.")
    print(f"  выходим в ноль при проскальзывании {r.mean() / 2 - FEE:.1f} б.п. на вход и столько же на выход")

    if len(r) < MIN_SIGNALS:
        verdict = f"вывода нет, сигналов меньше {MIN_SIGNALS}"
    elif mean > 0 and t > 2 and without_best > 0:
        verdict = "гипотеза подтверждена"
    else:
        verdict = "гипотеза не подтверждена"
    print(f"\nИтог: {verdict}")


if __name__ == "__main__":
    main()