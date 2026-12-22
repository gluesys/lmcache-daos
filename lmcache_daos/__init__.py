# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""DAOS storage backends for LMCache and SGLang HiCache.

Four data planes share this package:

* :mod:`lmcache_daos.connector` -- in-process ``RemoteConnector`` plugin;
* :mod:`lmcache_daos.mp` -- ``L2AdapterInterface`` behind LMCache's
  multiprocess cache server, so several vLLM/SGLang instances share one pinned L1;
* :mod:`lmcache_daos.sglang_hicache` -- SGLang 1.0+ HiCache dynamic L3 backend
  (zero-copy ``page_first_direct``, hybrid KV+Mamba ``v2``, capacity eviction,
  and ``rank_guard`` fault isolation, with zero ``lmcache`` dependency);
* :mod:`lmcache_daos.gds_backend` -- **experimental** GPU-direct backend that
  reads DAOS straight into GPU memory. Not for production; see the README.

This is the single source of the version: ``pyproject.toml`` reads
``__version__`` from here.
"""

from .serde import pack, unpack, prefix_size, parse_prefix

__all__ = ["pack", "unpack", "prefix_size", "parse_prefix", "__version__"]
__version__ = "0.3.0"
