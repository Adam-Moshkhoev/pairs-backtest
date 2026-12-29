"""XGBoost: можно ли заранее отобрать прибыльные сигналы? Правила: PREREGISTRATION_MODEL.md.

Запуск:
    python -m src.model         обучить на марте и апреле, выбрать настройки на мае
    python -m src.model test    один раз проверить на июне и июле
"""
import sys
from datetime import datetime, timezone

import numpy as np
import polars as pl
from xgboost import XGBRegressor

import config
from src.reaction import (COOLDOWN_MS, MAIN_HOLD, MAIN_LATENCY, MS_PER_DAY, THRESHOLD_BPS,
                          WINDOW_MS, find_signals, mean_and_t, trade_returns)

TRAIN, VALID, TEST = ["2025-03", "2025-04"], ["2025-05"], ["2025-06", "2025-07"]
LATENCIES = [0, 20, 50, 100, 200, 500]    # для таблицы «доход при разной задержке», мс
DEPTHS = [2, 3, 4]                        # глубина деревьев
TREES = [100, 300]                        # число деревьев
SHARES = [0.02, 0.05, 0.10, 0.20]         # какую долю лучших сделок берём
MIN_TRADES = 100
COST = 2 * (config.FEE_TIER_BPS["vip7"]["taker"] + config.SLIPPAGE_BPS)
TARGET = f"r_{MAIN_LATENCY}"


# ---------- 1. Признаки: только то, что известно в момент сигнала ----------

def load_trades(symbol: str, month: str) -> dict:
    """Сделки монеты за месяц и накопленный объём в USDT."""
    path = config.PROCESSED_DIR / "aggTrades" / f"{symbol}-aggTrades-{month}.parquet"
    df = pl.read_parquet(path, columns=["time", "price", "qty", "side"])
    t, p = df["time"].to_numpy(), df["price"].to_numpy()
    first, last = (str(datetime.fromtimestamp(x / 1000, timezone.utc).date()) for x in (t[0], t[-1]))
    if first != f"{month}-01" or not last.startswith(month):
        raise SystemExit(f"{symbol}: ждали {month}, а в файле данные {first} – {last}")
    usd = p * df["qty"].to_numpy()
    return {"t": t, "p": p, "vol": np.cumsum(usd), "flow": np.cumsum(usd * df["side"].to_numpy())}


def features(d: dict, sig_t: np.ndarray, side: np.ndarray, name: str) -> dict:
    """Признаки одной монеты. Плюс = в сторону движения BTC, минус = против."""
    def at(ago):                                          # последняя сделка не позже (сигнал − ago)
        return np.maximum(np.searchsorted(d["t"], sig_t - ago, side="right") - 1, 0)

    now, out = at(0), {}
    for ms in (200, 1_000, 5_000, 60_000):                # на сколько б.п. сдвинулась цена
        out[f"{name}_move_{ms}"] = side * (d["p"][now] / d["p"][at(ms)] - 1) * 10_000
    vol_1s = d["vol"][now] - d["vol"][at(1_000)]
    vol_5m = d["vol"][now] - d["vol"][at(300_000)]
    flow_1s = d["flow"][now] - d["flow"][at(1_000)]
    out[f"{name}_flow_1s"] = side * flow_1s / np.maximum(vol_1s, 1)      # перевес покупок/продаж, −1…1
    out[f"{name}_vol_burst"] = np.log1p(vol_1s) - np.log1p(vol_5m / 300)  # всплеск объёма
    path = np.log([d["p"][at(s * 1_000)] for s in range(1, 62)])         # цена раз в секунду за минуту
    out[f"{name}_noise_1m"] = np.diff(path, axis=0).std(axis=0) * 10_000  # насколько рынок бурный
    out[f"{name}_quiet_ms"] = sig_t - d["t"][now]                        # сколько мс не было сделок
    return out


def build_month(month: str) -> pl.DataFrame:
    """Таблица месяца: одна строка = один сигнал и одна монета. Сохраняется на диск."""
    out = config.PROCESSED_DIR / "model" / f"signals-{month}.parquet"
    if out.exists():
        return pl.read_parquet(out)
    print(f"Считаю признаки за {month}…")
    btc = load_trades(config.LEADER, month)
    sig_t, side = find_signals(btc["t"], btc["p"], WINDOW_MS, THRESHOLD_BPS, COOLDOWN_MS)
    btc_x = features(btc, sig_t, side, "btc")
    del btc                                               # освобождаем память
    parts = []
    for i, symbol in enumerate(config.FOLLOWERS):
        d = load_trades(symbol, month)
        x = {"time": sig_t, "coin": np.full(len(sig_t), i), "hour": sig_t // 3_600_000 % 24}
        x |= btc_x | features(d, sig_t, side, "alt")
        x["gap"] = x["btc_move_200"] - x["alt_move_200"]  # насколько монета отстала от BTC
        for lat in LATENCIES:
            x[f"r_{lat}"] = trade_returns(sig_t, side, d["t"], d["p"], lat, MAIN_HOLD)
        parts.append(pl.DataFrame(x))
    df = pl.concat(parts)
    df = df.filter(pl.all_horizontal(pl.col(f"r_{lat}").is_finite() for lat in LATENCIES))
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out)
    return df


def dataset(months: list[str]) -> pl.DataFrame:
    return pl.concat([build_month(m) for m in months])


# ---------- 2. Модель ----------

def matrix(df: pl.DataFrame) -> np.ndarray:
    return df.select(feature_names(df)).to_numpy()


def feature_names(df: pl.DataFrame) -> list[str]:
    return [c for c in df.columns if c != "time" and not c.startswith("r_")]


def fit(df: pl.DataFrame, depth: int, trees: int) -> XGBRegressor:
    """Модель предсказывает доход сделки в б.п. до издержек."""
    model = XGBRegressor(max_depth=depth, n_estimators=trees, learning_rate=0.03,
                         min_child_weight=100, subsample=0.7, colsample_bytree=0.7,
                         random_state=0, n_jobs=4)
    y = np.clip(df[TARGET].to_numpy(), -50, 50)           # редкие выбросы не должны решать всё
    return model.fit(matrix(df), y)


def score(df: pl.DataFrame, take: np.ndarray, column: str = TARGET) -> dict:
    """Результат отобранных сделок после издержек."""
    net = df[column].to_numpy()[take] - COST
    day = df["time"].to_numpy()[take] // MS_PER_DAY
    days = np.unique(day)
    if len(days) < 3:
        return {"n": len(net), "days": len(days), "mean": np.nan, "t": np.nan, "no_best": np.nan}
    mean, t = mean_and_t(net, day)
    total = np.array([net[day == d].sum() for d in days])
    return {"n": len(net), "days": len(days), "mean": mean, "t": t,
            "no_best": net[day != days[np.argmax(total)]].mean()}


def show(label: str, s: dict) -> None:
    print(f"  {label:<24}{s['n']:>7}{s['days']:>6}{s['mean']:>10.2f}{s['t']:>8.1f}{s['no_best']:>16.2f}")


HEAD = f"  {'':<24}{'сделок':>7}{'дней':>6}{'доход':>10}{'t':>8}{'без лучш. дня':>16}"


def choose(train: pl.DataFrame, valid: pl.DataFrame, verbose: bool) -> tuple:
    """Перебрать 24 варианта на мае, взять самый доходный из тех, где хотя бы 100 сделок."""
    best = None
    if verbose:
        print(f"\nМай, после издержек {COST:.1f} б.п.\n{HEAD}")
    for depth in DEPTHS:
        for trees in TREES:
            model = fit(train, depth, trees)
            pred = model.predict(matrix(valid))
            for share in SHARES:
                cut = np.quantile(pred, 1 - share)
                s = score(valid, pred >= cut)
                if verbose:
                    show(f"глуб. {depth}, дер. {trees}, {share:.0%}", s)
                if s["n"] >= MIN_TRADES and (best is None or s["mean"] > best[0]["mean"]):
                    best = (s, model, cut, depth, trees, share)
    if best is None:
        raise SystemExit(f"Ни в одном варианте нет {MIN_TRADES} сделок")
    return best


# ---------- 3. Запуск ----------

def main() -> None:
    testing = sys.argv[1:] == ["test"]
    train, valid = dataset(TRAIN), dataset(VALID)
    print(f"Обучение: {len(train)} строк, выбор настроек: {len(valid)} строк")
    _, model, cut, depth, trees, share = choose(train, valid, verbose=not testing)
    print(f"\nВыбрано: глубина {depth}, деревьев {trees}, берём {share:.0%} лучших "
          f"(прогноз от {cut:.2f} б.п.)")

    if not testing:
        order = np.argsort(-model.feature_importances_)[:8]
        names = feature_names(train)
        print("Самые важные признаки: " + ", ".join(f"{names[i]} {model.feature_importances_[i]:.0%}" for i in order))
        return

    test = dataset(TEST)
    pred = model.predict(matrix(test))
    take = pred >= cut
    simple_cut = np.quantile(valid["btc_move_200"].to_numpy(), 1 - share)
    simple = test["btc_move_200"].to_numpy() >= simple_cut
    result = score(test, take)

    print(f"\nПроверка: июнь и июль, после издержек {COST:.1f} б.п.\n{HEAD}")
    show("все сделки", score(test, np.ones(len(test), dtype=bool)))
    show(f"только BTC от {simple_cut:.1f} б.п.", score(test, simple))
    show("отбор моделью", result)
    print(f"\nТе же сделки модели при другой задержке\n{HEAD}")
    for lat in LATENCIES:
        show(f"{lat} мс", score(test, take, f"r_{lat}"))

    if result["n"] < MIN_TRADES:
        verdict = f"вывода нет, сделок меньше {MIN_TRADES}"
    elif result["mean"] > 0 and result["t"] > 2 and result["no_best"] > 0:
        verdict = "гипотеза подтверждена"
    else:
        verdict = "гипотеза не подтверждена"
    print(f"\nИтог: {verdict}")


if __name__ == "__main__":
    main()
