import numpy as np


def _array(values, name):
    result = np.asarray(values, dtype=np.float64)
    if result.ndim != 1 or not np.all(np.isfinite(result)):
        raise ValueError(f"Invalid {name}")
    return result


def sma(values, period=50):
    values = _array(values, "values")
    if not isinstance(period, int) or isinstance(period, bool) or period <= 0:
        raise ValueError("Invalid period")

    result = np.full(len(values), np.nan)
    if len(values) >= period:
        cumulative = np.concatenate(([0.0], np.cumsum(values)))
        result[period - 1:] = (
            cumulative[period:] - cumulative[:-period]
        ) / period
    return result


def rsi(closes, period=14):
    closes = _array(closes, "closes")
    if not isinstance(period, int) or isinstance(period, bool) or period <= 0:
        raise ValueError("Invalid period")

    result = np.full(len(closes), np.nan)
    if len(closes) <= period:
        return result

    changes = np.diff(closes)
    gains = np.maximum(changes, 0)
    losses = np.maximum(-changes, 0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    def calculate(gain, loss):
        if loss == 0:
            return 50.0 if gain == 0 else 100.0
        if gain == 0:
            return 0.0
        rs = gain / loss
        return 100 - 100 / (1 + rs)

    result[period] = calculate(avg_gain, avg_loss)

    for i in range(period + 1, len(closes)):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        result[i] = calculate(avg_gain, avg_loss)

    return result


def atr(highs, lows, closes, period=14):
    highs = _array(highs, "highs")
    lows = _array(lows, "lows")
    closes = _array(closes, "closes")

    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("Unequal input lengths")
    if not isinstance(period, int) or isinstance(period, bool) or period <= 0:
        raise ValueError("Invalid period")
    if np.any(highs < lows):
        raise ValueError("Invalid high/low")

    result = np.full(len(closes), np.nan)
    if len(closes) < period:
        return result

    tr = np.empty(len(closes))
    tr[0] = highs[0] - lows[0]

    if len(closes) > 1:
        tr[1:] = np.maximum.reduce((
            highs[1:] - lows[1:],
            np.abs(highs[1:] - closes[:-1]),
            np.abs(lows[1:] - closes[:-1]),
        ))

    current = float(np.mean(tr[:period]))
    result[period - 1] = current

    for i in range(period, len(closes)):
        current = (current * (period - 1) + tr[i]) / period
        result[i] = current

    return result


def swing_points(highs, lows, left=3, right=3):
    highs = _array(highs, "highs")
    lows = _array(lows, "lows")

    if len(highs) != len(lows):
        raise ValueError("Unequal input lengths")

    for value in (left, right):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError("Invalid swing window")

    if np.any(highs < lows):
        raise ValueError("Invalid high/low")

    swing_high = np.zeros(len(highs), dtype=bool)
    swing_low = np.zeros(len(lows), dtype=bool)

    width=left+right+1
    if len(highs)>=width:
        hw=np.lib.stride_tricks.sliding_window_view(highs,width)
        lw=np.lib.stride_tricks.sliding_window_view(lows,width)
        hc=hw[:,left,None]
        lc=lw[:,left,None]
        swing_high[left:len(highs)-right]=(hc[:,0]==hw.max(axis=1)) & ((hw==hc).sum(axis=1)==1)
        swing_low[left:len(lows)-right]=(lc[:,0]==lw.min(axis=1)) & ((lw==lc).sum(axis=1)==1)

    return swing_high, swing_low


def detect_divergences(
    highs, lows, rsi_values,
    swing_high, swing_low, swing_right=3
):
    highs = _array(highs, "highs")
    lows = _array(lows, "lows")

    rsi_values = np.asarray(rsi_values, dtype=np.float64)
    swing_high = np.asarray(swing_high, dtype=bool)
    swing_low = np.asarray(swing_low, dtype=bool)

    if not isinstance(swing_right, int) or isinstance(swing_right, bool) or swing_right < 1:
        raise ValueError("Invalid swing_right")

    lengths = {
        len(highs), len(lows), len(rsi_values),
        len(swing_high), len(swing_low)
    }
    if len(lengths) != 1:
        raise ValueError("Unequal input lengths")

    if np.any(highs < lows):
        raise ValueError("Invalid high/low")

    if np.any(np.isinf(rsi_values)):
        raise ValueError("Infinite RSI value")

    finite_rsi = rsi_values[np.isfinite(rsi_values)]
    if np.any(finite_rsi < 0) or np.any(finite_rsi > 100):
        raise ValueError("RSI outside 0-100 range")

    result = {
        "regular_bullish": False,
        "hidden_bullish": False,
        "regular_bearish": False,
        "hidden_bearish": False,
        "bullish_pivots": None,
        "bearish_pivots": None,
        "bullish_confirmed_at": None,
        "bearish_confirmed_at": None,
    }

    # A pivot is usable only when all right-side confirmation
    # candles are present in the supplied closed-candle dataset.
    last_confirmed_index = len(highs) - swing_right - 1

    if last_confirmed_index < 0:
        return result

    valid_indices = np.arange(len(highs)) <= last_confirmed_index

    hi = np.flatnonzero(
        swing_high & valid_indices & np.isfinite(rsi_values)
    )
    lo = np.flatnonzero(
        swing_low & valid_indices & np.isfinite(rsi_values)
    )

    if len(lo) >= 2:
        a, b = lo[-2:]

        result["regular_bullish"] = bool(
            lows[b] < lows[a] and rsi_values[b] > rsi_values[a]
        )
        result["hidden_bullish"] = bool(
            lows[b] > lows[a] and rsi_values[b] < rsi_values[a]
        )
        result["bullish_pivots"] = (int(a), int(b))
        result["bullish_confirmed_at"] = int(b + swing_right)

    if len(hi) >= 2:
        a, b = hi[-2:]

        result["regular_bearish"] = bool(
            highs[b] > highs[a] and rsi_values[b] < rsi_values[a]
        )
        result["hidden_bearish"] = bool(
            highs[b] < highs[a] and rsi_values[b] > rsi_values[a]
        )
        result["bearish_pivots"] = (int(a), int(b))
        result["bearish_confirmed_at"] = int(b + swing_right)

    return result


def calculate_indicators(
    candles,
    sma_period=50,
    rsi_period=14,
    atr_period=14,
    swing_left=3,
    swing_right=3,
):
    if not candles:
        raise ValueError("Candles cannot be empty")

    opens = _array([c.open for c in candles], "opens")
    highs = _array([c.high for c in candles], "highs")
    lows = _array([c.low for c in candles], "lows")
    closes = _array([c.close for c in candles], "closes")

    if np.any(highs < np.maximum(opens, closes)):
        raise ValueError("Invalid candle high")
    if np.any(lows > np.minimum(opens, closes)):
        raise ValueError("Invalid candle low")

    sma_values = sma(closes, sma_period)
    rsi_values = rsi(closes, rsi_period)
    atr_values = atr(highs, lows, closes, atr_period)

    swing_high, swing_low = swing_points(
        highs, lows, swing_left, swing_right
    )

    divergences = detect_divergences(
        highs, lows, rsi_values,
        swing_high, swing_low, swing_right
    )

    return {
        "sma": sma_values,
        "rsi": rsi_values,
        "atr": atr_values,
        "swing_high": swing_high,
        "swing_low": swing_low,
        "divergences": divergences,
    }
