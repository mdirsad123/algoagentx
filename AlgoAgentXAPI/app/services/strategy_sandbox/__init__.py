"""Isolated execution of user-authored strategy code (verification + backtest signals).

Untrusted source never runs in the API or worker process. ``executor.run_sandbox``
starts ``runner.py`` as a separate, resource-limited child process with a scrubbed
environment and exchanges plain JSON / raw numeric arrays with it (never pickle).
"""
