import os, asyncio, logging, redis
import numpy as np
from datetime import datetime
from ctrader_open_api import Client  # cTrader API (Spotware)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MATRIX_CTRADER")
db = redis.from_url(os.environ.get("REDIS_URL"), decode_responses=True)
SYMBOL = "USNDQ100"
TF = "M5"
# =========================
# MARKET CORE (UNCHANGED)
# =========================
class Market:
    @staticmethod
    def atr(candles, period=14):
        highs = np.array([c['high'] for c in candles])
        lows = np.array([c['low'] for c in candles])
        closes = np.array([c['close'] for c in candles])
        prev = np.roll(closes, 1)
        prev[0] = closes[0]
        tr = np.maximum(
            highs - lows,
            np.maximum(abs(highs - prev), abs(lows - prev))
        )
        return np.mean(tr[-period:])
    @staticmethod
    def trend(candles):
        closes = np.array([c['close'] for c in candles])
        fast = np.mean(closes[-10:])
        slow = np.mean(closes[-30:])
        if fast > slow: return "UP"
        if fast < slow: return "DOWN"
        return "SIDE"
    @staticmethod
    def liquidity_spike(candles):
        last = candles[-1]
        body = abs(last['close'] - last['open'])
        wick = last['high'] - last['low']
        return wick > body * 5
    @staticmethod
    def market_regime(candles):
        vol = np.std([c['close'] for c in candles[-30:]])
        return "CHOP" if vol < 0.2 else "TREND"
    # =========================
    # TRAILING (CTRADE FIXED)
    # =========================
    @staticmethod
    async def update_trailing_sl(conn, position, atr):
        try:
            current = position['price']
            open_price = position['entryPrice']
            sl = position.get('stopLoss') or 0
            tp = position.get('takeProfit')
            trail = atr * 0.8
            if position['side'] == "BUY":
                profit = current - open_price
                if profit > atr * 0.5 and (sl == 0 or sl < open_price):
                    await conn.modify_position(position['id'], open_price, tp)
                if profit > atr:
                    new_sl = current - trail
                    if sl == 0 or new_sl > sl:
                        await conn.modify_position(position['id'], new_sl, tp)
            elif position['side'] == "SELL":
                profit = open_price - current
                if profit > atr * 0.5 and (sl == 0 or sl > open_price):
                    await conn.modify_position(position['id'], open_price, tp)
                if profit > atr:
                    new_sl = current + trail
                    if sl == 0 or new_sl < sl:
                        await conn.modify_position(position['id'], new_sl, tp)
        except Exception as e:
            logger.error(f"TRAILING ERROR: {e}")
# =========================
# MATRIX ENGINE (CTRADE VERSION)
# =========================
class Matrix:
    @staticmethod
    async def execute(conn, symbol, price, atr, balance):
        sl = atr * 1.5
        tp = atr * 2.5
        offset = atr * 0.6
        lot = 0.01
        try:
            db.set("matrix_status", "CREATING")
            orders = [
                ("BUY_LIMIT", price - offset),
                ("SELL_STOP", price - offset),
                ("SELL_LIMIT", price + offset),
                ("BUY_STOP", price + offset),
            ]
            created = 0
            for typ, pr in orders:
                if typ == "BUY_LIMIT":
                    await conn.place_limit_order(
                        symbol, "BUY", lot, pr, pr - sl, pr + tp
                    )
                elif typ == "SELL_LIMIT":
                    await conn.place_limit_order(
                        symbol, "SELL", lot, pr, pr + sl, pr - tp
                    )
                elif typ == "BUY_STOP":
                    await conn.place_stop_order(
                        symbol, "BUY", lot, pr, pr - sl, pr + tp
                    )
                elif typ == "SELL_STOP":
                    await conn.place_stop_order(
                        symbol, "SELL", lot, pr, pr + sl, pr - tp
                    )
                created += 1
            if created == 4:
                db.set("matrix_active", "1")
                db.set("last_entry", str(datetime.utcnow().timestamp()))
                db.set("trade_count", int(db.get("trade_count") or 0) + 1)
                logger.info(f"CTRADE MATRIX EXECUTED | LOT={lot}")
            else:
                db.set("matrix_active", "0")
        except Exception as e:
            logger.error(f"MATRIX ERROR: {e}")
            db.set("matrix_active", "0")
# =========================
# RECOVERY (UNCHANGED LOGIC)
# =========================
class Recovery:
    @staticmethod
    async def follow_trade(conn, price, atr, trend):
        if db.get("recovery_active") == "1":
            return
        positions = await conn.get_positions()
        if len(positions) > 1:
            return
        try:
            dist = atr * 1.2
            lot = 0.01
            if trend == "UP":
                await conn.place_limit_order(SYMBOL, "BUY", lot, price - dist, price - dist * 1.5, price + dist * 2)
            elif trend == "DOWN":
                await conn.place_limit_order(SYMBOL, "SELL", lot, price + dist, price + dist * 1.5, price - dist * 2)
            db.set("recovery_active", "1")
            logger.info("RECOVERY DEPLOYED")
        except Exception as e:
            logger.error(f"RECOVERY ERROR: {e}")
# =========================
# SYNC (same logic)
# =========================
async def sync(conn):
    try:
        positions = await conn.get_positions()
        orders = await conn.get_orders()
        if len(positions) > 0:
            db.set("matrix_active", "LOCKED")
            db.set("recovery_trigger", "1")
        if len(positions) == 0 and len(orders) == 0:
            db.set("matrix_active", "0")
            db.set("recovery_trigger", "0")
            db.set("recovery_active", "0")
    except Exception as e:
        logger.error(f"sync error: {e}")
# =========================
# MAIN LOOP (UNCHANGED STRATEGY)
# =========================
async def run():
    conn = Client(
        os.environ["CTRADER_TOKEN"],
        os.environ["CTRADER_ACCOUNT_ID"]
    )
    await conn.connect()
    while True:
        try:
            candles = await conn.get_candles(SYMBOL, TF, 100)
            quote = await conn.get_quote(SYMBOL)
            balance = (await conn.get_account())["balance"]
            atr = Market.atr(candles)
            trend = Market.trend(candles)
            await sync(conn)
            # trailing update
            positions = await conn.get_positions()
            for pos in positions:
                await Market.update_trailing_sl(conn, pos, atr)
            candle_range = candles[-1]["high"] - candles[-1]["low"]
            if candle_range > atr * 2:
                continue
            if db.get("trading_locked") == "1":
                continue
            if not RiskShield.check_equity(balance):
                continue
            if not RiskShield.trade_limit():
                continue
            price = candles[-1]["close"]
            if len(await conn.get_orders()) == 0 and len(positions) == 0:
                if trend in ["UP", "DOWN"]:
                    await Matrix.execute(conn, SYMBOL, price, atr, balance)
            if len(positions) > 0 and db.get("recovery_trigger") == "1":
                await Recovery.follow_trade(conn, price, atr, trend)
                await Cleanup.clear_pending(conn)
        except Exception as e:
            logger.error(f"MAIN ERROR: {e}")
            await asyncio.sleep(5)
if __name__ == "__main__":
    asyncio.run(run())
