"""__init__.py — device-search: agentic search over your own files."""

__version__ = "0.1.0"

# THE MODEL CACHE MUST BE SETTLED BEFORE ANYTHING IMPORTS FASTEMBED.
#
# `config.py` sets FASTEMBED_CACHE_PATH, but only if it is imported first. `semantic.py`
# imports fastembed at module scope, so whichever module Python reaches first decides
# where 2.6 GB is written - and it was reaching fastembed first, leaving the cache path
# unset and the models in /var/folders/.../T.
#
# Importing config here makes the order unconditional: any `import device_search.*`
# runs this file first, and no later import can change it.
from . import config as _config  # noqa: F401,E402
