"""Simple trade journal for broker tradebook files (CSV or Excel).

Works with Zerodha automatically and with other brokers through a
"match your columns" step. Shows total P&L, win rate, best/worst day,
profit by hour, days with too many trades, and trading patterns worth
reviewing. The uploaded file is read in memory only and is never saved.
"""

import math
import re
from collections import deque

import pandas as pd
import plotly.express as px
import streamlit as st

# ---------- column matching ----------

# Names brokers commonly use, best guess first.
ALIASES = {
    "symbol": ["symbol", "scrip name", "scrip", "stock", "stock name", "instrument",
               "security", "security name", "trading symbol", "tradingsymbol",
               "company", "script", "name"],
    "side": ["trade type", "buy sell", "buy or sell", "b s", "side", "type",
             "transaction type", "trans type", "action", "buy sell flag"],
    "quantity": ["quantity", "qty", "traded qty", "trade qty", "quantity traded",
                 "filled qty", "traded quantity"],
    "price": ["price", "rate", "trade price", "traded price", "avg price",
              "average price", "net rate"],
    "date": ["trade date", "date", "trade dt", "order date", "execution date",
             "date time", "datetime", "timestamp"],
    "time": ["order execution time", "trade time", "execution time", "order time",
             "time"],
}

FIELDS = [
    ("symbol", "Stock name"),
    ("side", "Buy / Sell"),
    ("quantity", "Quantity"),
    ("price", "Price"),
    ("date", "Date (or date and time)"),
    ("time", "Time (optional)"),
]

BUY_WORDS = {"buy", "b", "bought", "purchase"}
SELL_WORDS = {"sell", "s", "sold", "sale"}


def norm(name):
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def guess_columns(columns):
    """Guess which column is which from the column names."""
    normed = {c: norm(c) for c in columns}
    found = {}
    for field, names in ALIASES.items():
        found[field] = None
        for name in names:
            match = next((c for c, n in normed.items() if n == name), None)
            if match is not None:
                found[field] = match
                break
    return found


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


def read_file(file):
    """Read an uploaded CSV or Excel file into a table (in memory only)."""
    if file.name.lower().endswith((".xlsx", ".xls")):
        raw = pd.read_excel(file)
    else:
        raw = pd.read_csv(file)
    raw.columns = [str(c).strip() for c in raw.columns]
    return raw.dropna(how="all")


def to_number(series):
    return pd.to_numeric(series.astype(str).str.replace(",", "", regex=False), errors="coerce")


def parse_dates(series):
    """Parse dates; Indian-style day-first dates are handled."""
    s = series.astype(str).str.strip()
    sample = s.iloc[0] if len(s) else ""
    iso = bool(re.match(r"^\d{4}[-/]\d{1,2}", sample))
    return pd.to_datetime(s, errors="coerce", dayfirst=not iso)


def clean_side(value):
    v = str(value).strip().lower()
    if v in BUY_WORDS:
        return "buy"
    if v in SELL_WORDS:
        return "sell"
    return None


def load_tradebook(raw, m):
    """Turn the raw table into clean trades using the chosen columns."""
    df = pd.DataFrame(
        {
            "symbol": raw[m["symbol"]].astype(str).str.strip(),
            "trade_type": raw[m["side"]].map(clean_side),
            "quantity": to_number(raw[m["quantity"]]).abs(),
            "price": to_number(raw[m["price"]]),
        },
        index=raw.index,
    )
    date_dt = parse_dates(raw[m["date"]])
    when = date_dt
    has_time = bool((date_dt.dt.normalize() != date_dt).any())

    if m.get("time"):
        t_str = raw[m["time"]].astype(str).str.strip()
        if t_str.str.contains(r"[-/]").mean() > 0.5:   # already date + time
            t = parse_dates(t_str)
        else:                                           # time only, add the date
            t = pd.to_datetime(date_dt.dt.strftime("%Y-%m-%d") + " " + t_str, errors="coerce")
        if t.notna().mean() >= 0.95:
            when = t.fillna(date_dt)
            has_time = True

    df["time"] = when
    df["trade_date"] = when.dt.date
    before = len(df)
    df = df.dropna(subset=["trade_type", "quantity", "price", "time"])
    df = df[df["quantity"] > 0]
    return df, has_time, before - len(df)


def match_trades(df):
    """Match buys with sells (first in, first out) within the same day and stock.

    Works for both normal trades (buy then sell) and short trades
    (sell then buy). Returns one row per matched trade, plus the number of
    positions that were left unmatched.
    """
    rows = []
    leftover = 0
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
                if side == "Long":  # selling a position bought earlier
                    pnl = (price - lot[1]) * used
                else:               # buying back a position sold earlier
                    pnl = (lot[1] - price) * used
                rows.append(
                    {
                        "date": day,
                        "symbol": symbol,
                        "side": side,
                        "entry_time": lot[2],
                        "exit_time": when,
                        "quantity": used,
                        "entry_price": lot[1],
                        "exit_price": price,
                        "entry_value": lot[1] * used,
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

        leftover += len(open_longs) + len(open_shorts)

    return pd.DataFrame(rows), leftover


def find_patterns(trades, revenge_minutes, late_hour, size_multiple):
    """Mark trades that match common behaviour patterns.

    revenge: entered soon after the previous trade closed at a loss
    bigger_after_loss: much bigger position than the losing trade before it
    late: entered at or after a chosen hour of the day
    """
    t = trades.sort_values(["date", "entry_time"]).reset_index(drop=True)
    t["revenge"] = False
    t["bigger_after_loss"] = False

    for _, g in t.groupby("date"):
        for i in g.index:
            entry = t.at[i, "entry_time"]
            earlier = g[(g["exit_time"] <= entry) & (g.index != i)]
            if earlier.empty:
                continue
            j = earlier["exit_time"].idxmax()          # most recently closed trade
            if t.at[j, "pnl"] >= 0:
                continue
            gap = (entry - t.at[j, "exit_time"]).total_seconds() / 60
            if gap <= revenge_minutes:
                t.at[i, "revenge"] = True
            if t.at[i, "entry_value"] > size_multiple * t.at[j, "entry_value"]:
                t.at[i, "bigger_after_loss"] = True

    t["late"] = pd.to_datetime(t["entry_time"]).dt.hour >= late_hour
    return t


def win_pct(frame):
    return (frame["pnl"] > 0).mean() * 100 if len(frame) else 0


def pattern_block(title, mask, trades, explain):
    flagged, rest = trades[mask], trades[~mask]
    st.markdown(f"**{title}**")
    if flagged.empty:
        st.write("None found with the current settings.")
        return
    line = (
        f"{len(flagged)} trades · total P&L {inr(flagged['pnl'].sum())} · "
        f"win rate {win_pct(flagged):.0f}%"
    )
    if not rest.empty:
        line += f" (all other trades: {win_pct(rest):.0f}%)"
    st.write(line)
    if len(flagged) < 5:
        st.caption("Only a few trades, so don't read too much into this.")
    st.caption(explain)


# ---------- the web page ----------

st.set_page_config(page_title="Trade Journal", page_icon="📒", layout="centered")

st.title("📒 Trade Journal")
st.caption("Upload your tradebook and see how you really trade.")
st.warning(
    "**Not investment advice.** This tool only looks at your past trades. "
    "It does not tell you what to buy or sell."
)

uploaded = st.file_uploader("Upload your tradebook (CSV or Excel file)", type=["csv", "xlsx"])

if uploaded is None:
    st.info(
        "**How to get your file:** in your broker's app or website, look for "
        "Reports → Tradebook (or Trade history / Order book), choose your dates "
        "and download it as CSV or Excel. Works with Zerodha automatically and "
        "with other brokers through the column-matching step."
    )
    st.caption("🔒 Your file is read in memory to build this report and is never saved.")
    st.stop()

try:
    raw = read_file(uploaded)
except Exception as e:
    st.error(f"Could not open this file. {e}")
    st.stop()

# --- column matching ---
guess = guess_columns(list(raw.columns))
needs_input = any(guess[k] is None for k, _ in FIELDS if k != "time")
mapping = {}
with st.expander("Column matching (check this if the numbers look wrong)", expanded=needs_input):
    st.caption(
        "Tell the app which column is which. It guesses automatically. "
        "If your columns look wrong, delete any extra rows above the table "
        "header in your file and upload it again."
    )
    for key, label in FIELDS:
        empty_label = "— none —" if key == "time" else "— choose —"
        options = [empty_label] + list(raw.columns)
        index = options.index(guess[key]) if guess[key] in options else 0
        choice = st.selectbox(label, options, index=index, key=f"map_{key}_{uploaded.name}")
        mapping[key] = None if choice == empty_label else choice
    st.caption("First rows of your file:")
    st.dataframe(raw.head(5), hide_index=True, width="stretch")

missing = [label for key, label in FIELDS if key != "time" and mapping[key] is None]
if missing:
    st.warning("Please choose the columns for: " + ", ".join(missing))
    st.stop()

try:
    data, has_time, skipped = load_tradebook(raw, mapping)
    trades, leftover = match_trades(data)
except Exception as e:
    st.error(f"Could not read your trades with these columns. {e}")
    st.stop()

if trades.empty:
    st.error(
        "No same-day buy/sell pairs found. This version only handles intraday "
        "trades (bought and sold on the same day). Check the column matching above."
    )
    st.stop()

if skipped:
    st.caption(f"{skipped} rows were skipped because buy/sell, number or date could not be read.")
if leftover:
    st.caption(
        f"{leftover} positions had no matching buy/sell on the same day "
        "(for example, trades held overnight) and are not counted."
    )

# --- headline numbers ---
total_pnl = trades["pnl"].sum()
wins = int((trades["pnl"] > 0).sum())
win_rate = wins / len(trades) * 100
daily = trades.groupby("date")["pnl"].sum()
best_day, worst_day = daily.idxmax(), daily.idxmin()

c1, c2 = st.columns(2)
c1.metric("Total P&L", inr(total_pnl))
c2.metric("Win rate", f"{win_rate:.0f}%")
c2.caption(f"{wins} of {len(trades)} trades were profitable")
c3, c4 = st.columns(2)
c3.metric("Best day", inr(daily.max()))
c3.caption(str(best_day))
c4.metric("Worst day", inr(daily.min()))
c4.caption(str(worst_day))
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
    st.info("Your file has no trade times, so the hour chart and timing patterns are not available.")

# --- too many trades ---
st.subheader("Days with too many trades")
per_day = trades.groupby("date").agg(Trades=("pnl", "size"), PnL=("pnl", "sum")).reset_index()
default_limit = max(4, math.ceil(2 * per_day["Trades"].mean()))
max_trades = max(int(per_day["Trades"].max()), 2)
limit = st.slider(
    "Flag days with more trades than:",
    min_value=1,
    max_value=max_trades,
    value=min(default_limit, max_trades),
)
busy_mask = per_day["Trades"] > limit
busy = per_day[busy_mask].copy()
if busy.empty:
    st.success(f"No days with more than {limit} trades. Nice and controlled.")
else:
    busy["P&L"] = busy["PnL"].apply(inr)
    busy = busy.rename(columns={"date": "Date"})[["Date", "Trades", "P&L"]]
    st.dataframe(busy, hide_index=True, width="stretch")
    n_busy = len(busy)
    st.caption(
        f"On {'this busy day' if n_busy == 1 else f'these {n_busy} busy days'} your "
        f"total P&L was {inr(per_day[busy_mask]['PnL'].sum())}. "
        f"Your average day has {per_day['Trades'].mean():.1f} trades."
    )

# --- patterns worth reviewing ---
st.subheader("Patterns worth reviewing")
if not has_time:
    st.info("These need trade times, which your file does not have.")
else:
    with st.expander("Adjust what counts as a pattern"):
        revenge_minutes = st.slider("Quick re-entry after a loss: within (minutes)", 1, 60, 10)
        late_hour = st.slider("Late-day trades: entered at or after (hour, 24h clock)", 10, 15, 13)
        size_multiple = st.slider("Bigger position: more than (times the losing trade before it)", 1.0, 3.0, 1.5, 0.1)

    pat = find_patterns(trades, revenge_minutes, late_hour, size_multiple)
    pattern_block(
        f"Quick re-entry after a loss (within {revenge_minutes} min)",
        pat["revenge"], pat,
        "A new trade started soon after your previous trade closed at a loss.",
    )
    pattern_block(
        f"Bigger position after a loss (over {size_multiple:g}x)",
        pat["bigger_after_loss"], pat,
        "A trade much larger than the losing trade that closed just before it.",
    )
    pattern_block(
        f"Late-day trades (entered at or after {late_hour}:00)",
        pat["late"], pat,
        "Compare this with your other trades to see if timing matters for you.",
    )
    st.caption(
        "These are hints from your own past data, not proof of a mistake "
        "and not advice. Review the trades before deciding anything."
    )

with st.expander("See every matched trade"):
    show = trades.drop(columns=["entry_value"], errors="ignore").copy()
    show["pnl"] = show["pnl"].round(2)
    st.dataframe(show, hide_index=True, width="stretch")

st.divider()
st.caption(
    "Not investment advice. Past results do not predict future results. "
    "Counts and P&L are based on same-day buy/sell pairs found in your file."
)
