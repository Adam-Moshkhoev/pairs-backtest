"""Отбор сильных сигналов: большое движение BTC и отставшая монета. Подбор на апреле.

Запуск: python -m src.selection
"""
import numpy as np
import polars as pl

import config
from src.reaction import (COOLDOWN_MS, MAIN_HOLD, MAIN_LATENCY, MS_PER_DAY, WINDOW_MS,
                          find_signals, load, mean_and_t, trade_returns)

THRESHOLDS = [5.0, 10.0, 15.0, 20.0]     # движение BTC за 200 мс, б.п.
GAPS = [None, 5.0, 10.0, 15.0]           # на сколько б.п. монета отстала; None: без отбора
MIN_TRADES = 100                         # меньше сделок: результату не верим
COST = 2 * (config.FEE_TIER_BPS["vip7"]["taker"] + config.SLIPPAGE_BPS)


def past_move(t, p, sig_t) -> np.ndarray:
    """Движение цены за WINDOW_MS до сигнала, б.п. Будущее не используется."""
    now = np.searchsorted(t, sig_t, side="right") - 1
    before = np.searchsorted(t, sig_t - WINDOW_MS, side="right") - 1
    out = np.full(len(sig_t), np.nan)
    ok = before >= 0
    out[ok] = (p[now[ok]] / p[before[ok]] - 1) * 10_000
    return out


def run() -> pl.DataFrame:
    """Все монеты × порог BTC × отставание → таблица."""
    btc_t, btc_p = load(config.LEADER)
    signals = {th: find_signals(btc_t, btc_p, WINDOW_MS, th, COOLDOWN_MS) for th in THRESHOLDS}
    moves = {th: past_move(btc_t, btc_p, s[0]) for th, s in signals.items()}
    parts = {}                                              # сделки всех монет вместе
    rows = []

    def add(symbol, th, gap, r, day):
        n = int((~np.isnan(r)).sum())
        enough = n >= MIN_TRADES and len(np.unique(day)) > 1
        mean, tstat = mean_and_t(r, day) if enough else (np.nan, np.nan)
        rows.append({"symbol": symbol, "threshold": th, "gap": gap, "n": n,
                     "mean_bps": mean, "t": tstat,
                     "t_net": (mean - COST) / (mean / tstat)})     # t после издержек

    for symbol in config.FOLLOWERS:
        t, p = load(symbol)
        for th, (sig_t, side) in signals.items():
            r = trade_returns(sig_t, side, t, p, MAIN_LATENCY, MAIN_HOLD)
            behind = side * (moves[th] - past_move(t, p, sig_t))   # BTC прошёл больше монеты на ...
            for gap in GAPS:
                keep = np.ones(len(r), bool) if gap is None else behind >= gap
                day = sig_t[keep] // MS_PER_DAY
                add(symbol, th, gap, r[keep], day)
                parts.setdefault((th, gap), []).append((r[keep], day))
    for (th, gap), chunks in parts.items():
        add("ВСЕ", th, gap, np.concatenate([c[0] for c in chunks]),
            np.concatenate([c[1] for c in chunks]))
    return pl.DataFrame(rows, schema_overrides={"gap": pl.Float64})


def report(df: pl.DataFrame) -> None:
    """Таблица по каждой монете и по всем вместе."""
    print(f"Задержка {MAIN_LATENCY} мс, держим {MAIN_HOLD // 1000} с. Издержки VIP-7: {COST:.1f} б.п.")
    print("В ячейке: доход ПОСЛЕ издержек, б.п. (t после издержек) число сделок. * – t > 2")
    for symbol in config.FOLLOWERS + ["ВСЕ"]:
        print(f"\n{symbol}")
        print("  BTC, б.п. " + "".join(
            f"{'все сделки' if g is None else f'отстала на {g:.0f}+':>24}" for g in GAPS))
        for th in THRESHOLDS:
            line = f"  {th:>6.0f}+   "
            for gap in GAPS:
                same_gap = pl.col("gap").is_null() if gap is None else pl.col("gap") == gap
                x = df.filter((pl.col("symbol") == symbol) & (pl.col("threshold") == th) & same_gap)
                x = x.row(0, named=True)
                if np.isnan(x["mean_bps"]):
                    cell = f"мало данных {x['n']}"
                else:
                    star = "*" if x["t_net"] > 2 else ""
                    cell = f"{star}{x['mean_bps'] - COST:.2f} ({x['t_net']:.1f}) {x['n']}"
                line += f"{cell:>24}"
            print(line)


if __name__ == "__main__":
    result = run()
    out = config.ROOT / "reports" / f"selection_{config.LEADLAG_MONTH}.parquet"
    out.parent.mkdir(exist_ok=True)
    result.write_parquet(out)
    report(result)