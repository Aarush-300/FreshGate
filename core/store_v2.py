"""Factory returning SQLiteV2Store or MongoV2Store based on FreshGate store configuration."""

from __future__ import annotations

import os
import threading
from typing import Optional, Union

from core.mongo import uses_mongo_store
from core.mongo_store_v2 import MongoV2Store
from core.persistence_v2 import SQLiteV2Store

_lock = threading.Lock()
_sqlite_instances: dict[str, SQLiteV2Store] = {}
_mongo_instance: Optional[MongoV2Store] = None


def default_v2_db_path() -> str:
    return (
        os.getenv("FRESHGATE_V2_DB_PATH")
        or os.getenv("FRESHGATE_FEATURE_DB_PATH")
        or os.path.join(os.getcwd(), "freshgate_features.db")
    )


def get_v2_store(db_path: Optional[str] = None) -> Union[SQLiteV2Store, MongoV2Store]:
    """Return configured V2 store backend without mutating unrelated databases."""
    if not db_path and uses_mongo_store():
        global _mongo_instance
        with _lock:
            if _mongo_instance is None:
                _mongo_instance = MongoV2Store()
            return _mongo_instance

    target_path = os.path.abspath(db_path or default_v2_db_path())
    with _lock:
        store = _sqlite_instances.get(target_path)
        if store is None:
            store = SQLiteV2Store(target_path)
            _sqlite_instances[target_path] = store
        return store


def reset_v2_store_cache() -> None:
    global _mongo_instance
    with _lock:
        _sqlite_instances.clear()
        _mongo_instance = None
