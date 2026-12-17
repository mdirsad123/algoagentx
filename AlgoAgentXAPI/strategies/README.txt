Strategy files in this directory

- NAS100_V4_24.py, XAUUSD_V9_6.py: reference copies of the owner-private single-file
  strategies. Live trading runs the copy stored in the database, not these files.
- gbpusd_v111_native_runtime.py: live runtime of the private GBPUSD V11.1 strategy.
- nas100_v424_native_runtime.py: do not delete; the GBPUSD runtime imports it, and the
  NAS100 parity tool uses it as the reference.
- every_two_candle_color_demo.py: the only built-in demo template.
- base_strategy.py: shared base class.
