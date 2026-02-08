import os
import time
import logging
import requests
from dotenv import load_dotenv
from apscheduler.schedulers.blocking import BlockingScheduler

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# In-memory snapshot for hourly diffs
prev_snapshot = {}


def fetch_leaderboard():
    resp = requests.get(LEADERBOARD_URL, timeout=60)
    resp.raise_for_status()
    return resp.json()["leaderboardRows"]


def parse_day_perf(row):
    for window_name, perf in row["windowPerformances"]:
        if window_name == "day":
            return perf
    return None


# ── 12-HOUR PnL REPORT ──────────────────────────────────────

def calc_stats(rows):
    positive, negative = [], []

    for r in rows:
        day_perf = parse_day_perf(r)
        if day_perf is None:
            continue

        pnl = float(day_perf["pnl"])
        vol = float(day_perf["vlm"])

        # Skip inactive traders (no trades in last 24h)
        if pnl == 0 and vol == 0:
            continue

        entry = {
            "address": r["ethAddress"],
            "display": r.get("displayName") or r["ethAddress"][:10] + "...",
            "pnl": pnl,
            "roi": float(day_perf["roi"]) * 100,
            "volume": vol,
            "account_value": float(r["accountValue"]),
        }

        if pnl > 0:
            positive.append(entry)
        elif pnl < 0:
            negative.append(entry)

    total = len(positive) + len(negative)
    total_pnl = sum(e["pnl"] for e in positive) + sum(e["pnl"] for e in negative)

    positive.sort(key=lambda x: x["pnl"], reverse=True)
    negative.sort(key=lambda x: x["pnl"])

    top5_winners = positive[:5]
    top5_losers = negative[:5]

    return {
        "total_traders": total,
        "positive_count": len(positive),
        "negative_count": len(negative),
        "pct_positive": (len(positive) / total * 100) if total else 0,
        "pct_negative": (len(negative) / total * 100) if total else 0,
        "total_pnl": total_pnl,
        "top5_winners": top5_winners,
        "top5_losers": top5_losers,
    }


def build_message(stats):
    ts = time.strftime("%d %b %Y, %H:%M UTC", time.gmtime())

    lines = [
        f"{'='*34}",
        f"  HYPERLIQUID 24H PnL REPORT",
        f"  {ts}",
        f"{'='*34}",
        "",
        f"Active traders (24h): {stats['total_traders']:,}",
        f"Net PnL (all traders): {fmt_usd(stats['total_pnl'])}",
        "",
        f"Profitable:  {stats['positive_count']:,}  ({stats['pct_positive']:.1f}%)",
        f"In loss:     {stats['negative_count']:,}  ({stats['pct_negative']:.1f}%)",
        "",
        "--- TOP 5 WINNERS ---",
    ]

    for i, w in enumerate(stats["top5_winners"], 1):
        name = w["display"] if w["display"] != w["address"][:10] + "..." else fmt_address(w["address"])
        lines.append(f"{i}. {name}")
        lines.append(f"   PnL: {fmt_usd(w['pnl'])}  |  ROI: {w['roi']:+.2f}%")

    lines.append("")
    lines.append("--- TOP 5 LOSERS ---")

    for i, l in enumerate(stats["top5_losers"], 1):
        name = l["display"] if l["display"] != l["address"][:10] + "..." else fmt_address(l["address"])
        lines.append(f"{i}. {name}")
        lines.append(f"   PnL: {fmt_usd(l['pnl'])}  |  ROI: {l['roi']:+.2f}%")

    lines.append("")
    lines.append(f"{'='*34}")

    return "\n".join(lines)


def run_daily_alert():
    log.info("Fetching leaderboard for 24h report...")
    try:
        rows = fetch_leaderboard()
        stats = calc_stats(rows)
        msg = build_message(stats)
        log.info("Stats: %d traders, %.1f%% profitable", stats["total_traders"], stats["pct_positive"])
        send_telegram(f"<pre>{msg}</pre>")
    except Exception:
        log.exception("Daily alert failed")


# ── HOURLY PULSE ─────────────────────────────────────────────

def build_snapshot(rows):
    snap = {}
    for r in rows:
        day_perf = parse_day_perf(r)
        if day_perf is None:
            continue
        addr = r["ethAddress"]
        snap[addr] = {
            "display": r.get("displayName") or None,
            "pnl": float(day_perf["pnl"]),
            "vlm": float(day_perf["vlm"]),
            "account_value": float(r["accountValue"]),
        }
    return snap


def calc_hourly_stats(old_snap, new_snap):
    active_this_hour = 0
    hourly_volume = 0.0
    hourly_pnl_shift = 0.0
    biggest_winner = {"addr": None, "display": None, "delta": 0}
    biggest_loser = {"addr": None, "display": None, "delta": 0}

    for addr, new in new_snap.items():
        old = old_snap.get(addr)
        if old is None:
            # New trader appeared — count as active if they have volume
            if new["vlm"] > 0:
                active_this_hour += 1
                hourly_volume += new["vlm"]
                pnl_delta = new["pnl"]
                hourly_pnl_shift += pnl_delta
                if pnl_delta > biggest_winner["delta"]:
                    biggest_winner = {"addr": addr, "display": new["display"], "delta": pnl_delta}
                if pnl_delta < biggest_loser["delta"]:
                    biggest_loser = {"addr": addr, "display": new["display"], "delta": pnl_delta}
            continue

        vol_delta = new["vlm"] - old["vlm"]
        pnl_delta = new["pnl"] - old["pnl"]

        if vol_delta > 0:
            active_this_hour += 1
            hourly_volume += vol_delta
            hourly_pnl_shift += pnl_delta

            if pnl_delta > biggest_winner["delta"]:
                biggest_winner = {"addr": addr, "display": new["display"], "delta": pnl_delta}
            if pnl_delta < biggest_loser["delta"]:
                biggest_loser = {"addr": addr, "display": new["display"], "delta": pnl_delta}

    return {
        "active_this_hour": active_this_hour,
        "hourly_volume": hourly_volume,
        "hourly_pnl_shift": hourly_pnl_shift,
        "biggest_winner": biggest_winner,
        "biggest_loser": biggest_loser,
    }


def build_hourly_message(stats):
    ts = time.strftime("%d %b %Y, %H:%M UTC", time.gmtime())

    w = stats["biggest_winner"]
    l = stats["biggest_loser"]
    w_name = w["display"] or (fmt_address(w["addr"]) if w["addr"] else "N/A")
    l_name = l["display"] or (fmt_address(l["addr"]) if l["addr"] else "N/A")

    lines = [
        f"{'='*34}",
        f"  HYPERLIQUID HOURLY PULSE",
        f"  {ts}",
        f"{'='*34}",
        "",
        f"Active traders (1h): {stats['active_this_hour']:,}",
        f"Hourly volume:       {fmt_usd(stats['hourly_volume'])}",
        f"Net PnL shift (1h):  {fmt_usd(stats['hourly_pnl_shift'])}",
        "",
        f"Biggest winner (1h):",
        f"  {w_name}  {fmt_usd(w['delta'])}",
        f"Biggest loser (1h):",
        f"  {l_name}  {fmt_usd(l['delta'])}",
        "",
        f"{'='*34}",
    ]

    return "\n".join(lines)


def run_hourly_alert():
    global prev_snapshot
    log.info("Fetching leaderboard for hourly pulse...")
    try:
        rows = fetch_leaderboard()
        new_snap = build_snapshot(rows)

        if prev_snapshot:
            stats = calc_hourly_stats(prev_snapshot, new_snap)
            msg = build_hourly_message(stats)
            log.info("Hourly: %d active, volume %s", stats["active_this_hour"], fmt_usd(stats["hourly_volume"]))
            send_telegram(f"<pre>{msg}</pre>")
        else:
            log.info("First run — storing snapshot, hourly alert will fire next hour")

        prev_snapshot = new_snap
    except Exception:
        log.exception("Hourly alert failed")


# ── SHARED UTILS ─────────────────────────────────────────────

def fmt_usd(val):
    sign = "+" if val >= 0 else ""
    if abs(val) >= 1_000_000:
        return f"{sign}${val / 1_000_000:,.2f}M"
    if abs(val) >= 1_000:
        return f"{sign}${val / 1_000:,.2f}K"
    return f"{sign}${val:,.2f}"


def fmt_address(addr):
    return f"{addr[:6]}...{addr[-4:]}"


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    resp = requests.post(url, json=payload, timeout=30)
    if not resp.ok:
        log.error("Telegram send failed: %s %s", resp.status_code, resp.text)
    else:
        log.info("Alert sent to Telegram")
    return resp.ok


# ── MAIN ─────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("Hyperliquid PnL Bot starting...")

    # Send 24h report immediately
    run_daily_alert()

    # Take first snapshot so hourly diff works on next tick
    log.info("Taking initial snapshot for hourly diffs...")
    try:
        rows = fetch_leaderboard()
        prev_snapshot = build_snapshot(rows)
        log.info("Snapshot stored: %d traders", len(prev_snapshot))
    except Exception:
        log.exception("Initial snapshot failed")

    scheduler = BlockingScheduler()
    scheduler.add_job(run_daily_alert, "interval", hours=12)
    scheduler.add_job(run_hourly_alert, "interval", hours=1)
    log.info("Scheduler running — 24h report every 12h, hourly pulse every 1h. Ctrl+C to stop.")
    try:
        scheduler.start()
    except KeyboardInterrupt:
        log.info("Bot stopped.")
