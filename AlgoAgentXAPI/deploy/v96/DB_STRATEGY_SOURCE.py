# AlgoAgentX XAUUSD M5 V9.6 DB strategy entrypoint.
# Paste this exact source into the existing V9.6 strategy source editor after
# installing the trusted runtime module from the V9.6 deployment ZIP.
# The runtime now defaults v95_bos_enabled=False: only the V9.5 BOS_RETEST
# add-on is off; the frozen V9.32 baseline, V9.42 and N8/RM1 remain active.
from strategies.v96_native_runtime import V96NativeIncrementalStrategy

class Strategy(V96NativeIncrementalStrategy):
    def generate(self):
        return super().generate()

    def initialize(self, history, context=None):
        return super().initialize(history, context)

    def on_closed_bar(self, bar):
        return super().on_closed_bar(bar)

    def snapshot(self):
        return super().snapshot()

    def restore(self, snapshot, context=None):
        return super().restore(snapshot, context)
