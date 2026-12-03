"""Profile native initialize and steady-state on_closed_bar steps."""
import cProfile
import io
import pstats
import sys

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import Timer, load_candles, read_source  # noqa: E402
from app.services.dynamic_strategy_loader import load_dynamic_strategy_class  # noqa: E402

df = load_candles()
cls = load_dynamic_strategy_class(read_source())
warm = df.iloc[:80000].reset_index(drop=True)
s = cls(warm)
prof = cProfile.Profile()
prof.enable()
with Timer() as t:
    s.initialize(warm, {})
prof.disable()
print("init", round(t.s, 1))
st = io.StringIO()
pstats.Stats(prof, stream=st).sort_stats("tottime").print_stats(18)
print(st.getvalue()[:5000])
for i in range(2):
    s.on_closed_candle(df.iloc[80000 + i].to_dict())
prof = cProfile.Profile()
prof.enable()
with Timer() as t:
    for i in range(2, 5):
        s.on_closed_candle(df.iloc[80000 + i].to_dict())
prof.disable()
print("3 steps", round(t.s, 2))
st = io.StringIO()
pstats.Stats(prof, stream=st).sort_stats("tottime").print_stats(25)
print(st.getvalue()[:7000])
