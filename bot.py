"""Telegram bot entry point backed by the shared Drn AI Core.

The canonical implementation is synchronized from the Android/backend repository.
Keep this file as a compatibility entry point for existing Termux scripts.
"""

import sys
from android_backend import shared_core as _core

# Product release and shared engine versions are reported independently.
_core.BOT_RELEASE_VERSION = "4.1.43"
sys.modules[__name__] = _core

if __name__ == "__main__":
    _core.main()
