"""Simple trade journal for Zerodha tradebook CSV files.

Upload a tradebook, get: total P&L, win rate, best/worst day,
profit by hour of day, and days with too many trades.
The uploaded file is read in memory only and is never saved.
"""

import math
from collections import deque

import pandas as pd
import plotly.express as px
import streamlit as st

REQUIRED_COLUMNS = ["symbol", "trade_date", "trade_type", "quantity", "price"]


# ---------- helper functions ----------

def inr(x):
    """Format a number as rupees with Indian digit grouping, e.g. -₹1,23,456."""
    sign = "-" if x < 0 else ""
    n = f"{abs(round(x)):d}"
    if len(n) > 3:
        head, tail = n[:-3], n[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        n = ",".join(parts) + "," + tail
    return f"{sign}₹{n}"


def load_tradebook(file):
    """Read the uploaded CSV (in memory) and clean it up."""
    df = pd.read_csv(file)
    df.columns = [c.strip().lower() for c in df.columns]

    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(
            "These columns are missing from your file: " + ", ".join(missing)
        )

    df["trade_type"] = df["trade_type"].astype(str).str.strip().str.lower()
    df["quantity"] = pd.to_numeric(df["quantity"], errors="coerce")
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.date
    df = df.dropna(subset=["quantity", "price", "trade_date"])
    df = df[df["trade_type"].isin(["buy", "sell"])]

    # Use the exact time if the file has it, otherwise only the date.
    has_time = "order_execution_time" in df.columns
    if has_time:
        df["time"] = pd.to_datetime(df["order_execution_time"], errors="coerce")
        has_time = df["time"].notna().all()
    if not has_time:
        df["time"] = pd.to_datetime(df["trade_date"])
    return df, has_time


def match_trades(df):
    """Match buys with sells (first in, first out) within the same day and stock.

    Works for both normal trades (buy then sell) and short trades
    (sell then buy). Returns one row per matched trade.
    """
    rows = []
    for (day, symbol), g in df.groupby(["trade_date", "symbol"]):
        g = g.sort_values("time")
        open_longs = deque()   # bought, waiting to be sold
        open_shorts = deque()  # sold, waiting to be bought back

        for r in g.itertuples():
            qty, price, when = r.quantity, r.price, r.time
            if r.trade_type == "buy":
                opened, opposite, side = open_longs, open_shorts, "Short"
            else:
                opened, opposite, side = open_shorts, open_longs, "Long"

            # First close any opposite positions that are waiting.
            while qty > 0 and opposite:
                lot = opposite[0]
                used = min(qty, lot[0])
                if side == "Long":  # we are selling a position bought earlier
                    pnl = (price - lot[1]) * used
                else:               # we are buying back a position sold earlier
                    pnl = (lot[1] - price) * used
                rows.append(
                    {
                        "date": day,
                        "symbol": symbol,
                        "side": side,
                        "entry_time": lot[2],
                        "quantity": used,
                        "pnl": pnl,
                    }
                )
                lot[0] -= used
                qty -= used
                if lot[0] == 0:
                    opposite.popleft()

            # Anything left over starts a new open position.
            if qty > 0:
                opened.append([qty, price, when])

    return pd.DataFrame(rows)


# ---------- the web page ----------

st.set_page_config(page_title="Trade Journal", page_icon="📒", layout="centered")

st.title("📒 Trade Journal")
st.caption("Upload your Zerodha tradebook and see how you really trade.")
st.warning(
    "**Not investment advice.** This tool only looks at your past trades. "
    "It does not tell you what to buy or sell."
)

uploaded = st.file_uploader("Upload your tradebook (CSV file)", type="csv")

if uploaded is None:
    st.info(
        "**How to get your file:** log in to Zerodha Console → Reports → "
        "Tradebook → choose your dates → download as CSV."
    )
    st.caption(
        "🔒 Your file is read in memory to build this report and is never saved."
    )
    st.stop()

try:
    data, has_time = load_tradebook(uploaded)
except Exception as e:
    st.error(f"Could not read this file. {e}")
    st.stop()

trades = match_trades(data)

if trades.empty:
    st.error(
        "No same-day buy/sell pairs found. This first version only handles "
        "intraday trades (bought and sold on the same day)."
    )
    st.stop()

# --- headline numbers ---
total_pnl = trades["pnl"].sum()
wins = (trades["pnl"] > 0).sum()
win_rate = wins / len(trades) * 100
daily = trades.groupby("date")["pnl"].sum()
best_day, worst_day = daily.idxmax(), daily.idxmin()

c1, c2 = st.columns(2)
c1.metric("Total P&L", inr(total_pnl))
c2.metric("Win rate", f"{win_rate:.0f}%", f"{wins} of {len(trades)} trades", delta_color="off")
c3, c4 = st.columns(2)
c3.metric("Best day", inr(daily.max()), str(best_day), delta_color="off")
c4.metric("Worst day", inr(daily.min()), str(worst_day), delta_color="off")
st.caption("P&L is before brokerage, STT and other charges.")

# --- daily P&L ---
st.subheader("Profit and loss by day")
daily_df = daily.reset_index()
daily_df.columns = ["Date", "P&L"]
daily_df["Result"] = daily_df["P&L"].apply(lambda v: "Profit" if v >= 0 else "Loss")
fig_day = px.bar(
    daily_df, x="Date", y="P&L", color="Result",
    color_discrete_map={"Profit": "#2e9e5b", "Loss": "#d64545"},
)
fig_day.update_layout(showlegend=False, xaxis_title=None, yaxis_title="₹")
st.plotly_chart(fig_day, width="stretch")

# --- profit by hour ---
st.subheader("Profit by hour of day")
if has_time:
    trades["hour"] = pd.to_datetime(trades["entry_time"]).dt.hour
    by_hour = trades.groupby("hour")["pnl"].sum().reset_index()
    by_hour["Time"] = by_hour["hour"].apply(lambda h: f"{h}:00")
    by_hour["Result"] = by_hour["pnl"].apply(lambda v: "Profit" if v >= 0 else "Loss")
    fig_hour = px.bar(
        by_hour, x="Time", y="pnl", color="Result",
        color_discrete_map={"Profit": "#2e9e5b", "Loss": "#d64545"},
    )
    fig_hour.update_layout(showlegend=False, xaxis_title="Hour you entered the trade", yaxis_title="₹")
    st.plotly_chart(fig_hour, width="stretch")
    worst_hour = by_hour.loc[by_hour["pnl"].idxmin()]
    if worst_hour["pnl"] < 0:
        st.caption(
            f"Your weakest hour is **{worst_hour['Time']}**, "
            f"where trades lost {inr(abs(worst_hour['pnl']))} in total."
        )
else:
    st.info("Your file has no trade times, so the hour chart is not available.")

# --- too many trades ---
st.subheader("Days with too many trades")
per_day = trades.groupby("date").agg(Trades=("pnl", "size"), PnL=("pnl", "sum")).reset_index()
default_limit = max(4, math.ceil(2 * per_day["Trades"].mean()))
max_trades = int(per_day["Trades"].max())
limit = st.slider(
    "Flag days with more trades than:",
    min_value=1,
    max_value=max(max_trades, 2),
    value=min(default_limit, max(max_trades, 2)),
)
busy = per_day[per_day["Trades"] > limit].copy()
if busy.empty:
    st.success(f"No days with more than {limit} trades. Nice and controlled.")
else:
    busy["P&L"] = busy["PnL"].apply(inr)
    busy = busy.rename(columns={"date": "Date"})[["Date", "Trades", "P&L"]]
    st.dataframe(busy, hide_index=True, width="stretch")
    busy_pnl = per_day[per_day["Trades"] > limit]["PnL"].sum()
    st.caption(
        f"On these {len(busy)} busy days your total P&L was {inr(busy_pnl)}. "
        f"Your average day has {per_day['Trades'].mean():.1f} trades."
    )

st.divider()
st.caption(
    "Not investment advice. Past results do not predict future results. "
    "Counts and P&L are based on same-day buy/sell pairs found in your file."
)
