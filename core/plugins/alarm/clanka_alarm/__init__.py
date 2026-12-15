"""clanka alarm: timers and recurring alarms for Hermes on the Pi.

Standard library only, so the daemon (``alarmd``), the ``alarm`` CLI and the
Hermes plugin share one package without a virtualenv. Modules use relative
imports only: the plugin loads this as ``<plugin namespace>.clanka_alarm`` and
the CLI as top-level ``clanka_alarm``.
"""

__version__ = "0.1.0"
