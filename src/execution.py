"""Цены, по которым купили бы мы: вход по ask, выход по bid (для шорта наоборот)."""
import numpy as np
import polars as pl

import config
from src.model import load_trades
from src.reaction import (COOLDOWN_MS, MAIN_HOLD, MAIN_LATENCY, THRESHOLD_BPS, WINDOW_MS,
                          find_signals, mean_and_t)


def load_side(symbol: str, month: str, taker: int) -> dict:
    """Сделки монеты, которые начал покупатель (+1, цена ask) или продавец (−1, цена bid)."""
    path = config.PROCESSED_DIR / "aggTrades" / f"{symbol}-aggTrades-{month}.parquet"
    df = pl.read_parquet(path, columns=["time", "price", "qty", "side"]).filter(pl.col("side") == taker)
    p, q = df["price"].to_numpy(), df["qty"].to_numpy()
    return {"t": df["time"].to_numpy(), "p": p,
            "usd": np.concatenate([[0.0], np.cumsum(p * q)]),      # накопленный объём, USDT
            "qty": np.concatenate([[0.0], np.cumsum(q)])}          # накопленный объём, монеты


def fill(d: dict, when: np.ndarray, size: float) -> tuple[np.ndarray, np.ndarray]:
    """Средняя цена и время ожидания, если набирать size USDT из сделок после момента when.

    size = 0: цена первой сделки.
    """
    i = np.searchsorted(d["t"], when, side="right")                # первая подходящая сделка
    if size == 0:
        j = i
    else:
        j = np.searchsorted(d["usd"], d["usd"][i] + size, side="left") - 1    # на ней набрали весь объём
    price, wait = np.full(len(when), np.nan), np.full(len(when), np.nan)
    ok = j < len(d["t"])
    i, j = i[ok], j[ok]
    if size == 0:
        price[ok] = d["p"][i]
    else:
        rest = size - (d["usd"][j] - d["usd"][i])                  # сколько USDT осталось на последнюю сделку
        price[ok] = size / (d["qty"][j] - d["qty"][i] + rest / d["p"][j])
    wait[ok] = d["t"][j] - when[ok]
    return price, wait


def real_returns(trades: pl.DataFrame, sizes=(0,)) -> dict:
    """Доход каждой сделки до комиссий по ценам ask/bid: {размер: (доход в б.п., ожидание входа в мс)}."""
    sig, coin = trades["time"].to_numpy(), trades["coin"].to_numpy()
    month_of = pl.from_epoch(trades["time"], time_unit="ms").dt.strftime("%Y-%m").to_numpy()
    side = np.zeros(len(sig), dtype=int)
    enter = {s: np.full(len(sig), np.nan) for s in sizes}
    leave = {s: np.full(len(sig), np.nan) for s in sizes}
    wait = {s: np.full(len(sig), np.nan) for s in sizes}

    for month in np.unique(month_of):
        btc = load_trades(config.LEADER, month)
        sig_t, sig_side = find_signals(btc["t"], btc["p"], WINDOW_MS, THRESHOLD_BPS, COOLDOWN_MS)
        del btc                                                    # освобождаем память
        here = month_of == month
        pos = np.searchsorted(sig_t, sig[here])
        assert (sig_t[pos] == sig[here]).all()                     # каждый сигнал нашёлся
        side[here] = sig_side[pos]                                 # +1 покупаем, −1 шортим
        for i in np.unique(coin[here]):
            for taker in (1, -1):
                d = load_side(config.FOLLOWERS[i], month, taker)
                k_in = here & (coin == i) & (side == taker)        # входим на этой стороне
                k_out = here & (coin == i) & (side == -taker)      # выходим на этой стороне
                for s in sizes:
                    enter[s][k_in], wait[s][k_in] = fill(d, sig[k_in] + MAIN_LATENCY, s)
                    leave[s][k_out], _ = fill(d, sig[k_out] + MAIN_LATENCY + MAIN_HOLD, s)
    return {s: (side * (leave[s] / enter[s] - 1) * 10_000, wait[s]) for s in sizes}


def stats(net: np.ndarray, day: np.ndarray) -> dict:
    """Сделки, дни, средний доход, t и доход без лучшего дня."""
    mean, t = mean_and_t(net, day)
    days = np.unique(day)
    total = np.array([net[day == d].sum() for d in days])
    return {"n": len(net), "days": len(days), "mean": mean, "t": t,
            "no_best": net[day != days[np.argmax(total)]].mean()}
