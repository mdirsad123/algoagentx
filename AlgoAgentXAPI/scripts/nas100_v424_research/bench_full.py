"""Time the frozen V4.24 generate() and save the full-history reference ledger."""
import sys

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import OUT, Timer, data_sha256, exec_source, ledger, load_candles, read_source  # noqa: E402

df = load_candles()
print("bars", len(df), df.Date.iloc[0], df.Date.iloc[-1], "data_sha256", data_sha256(df))
ns = exec_source(read_source())
S = ns["Strategy"]
with Timer() as t:
    out80 = S(df.iloc[-80000:].reset_index(drop=True)).generate()
print("generate_80k_seconds", round(t.s, 2))
with Timer() as t:
    full = S(df.copy()).generate()
print("generate_full_seconds", round(t.s, 2), "rows", len(full))
led = ledger(full)
led.insert(0, "Date", df.Date.values)
led.to_pickle(f"{OUT}/v424_full_reference.pkl")
print(led.Position.value_counts().to_dict())
print(led.signal_reason.str.split("|").str[0].value_counts().head(40).to_string())
