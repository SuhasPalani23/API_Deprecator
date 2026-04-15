"""MongoDB data layer.

Collections:
  providers   {_id, name}
  models      {_id, provider, name, category, status, last_checked, last_note}
  subscribers {_id, email, subscribed_at, active}
  check_log   {_id, run_at, provider, summary}
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from bson import ObjectId
from pymongo import MongoClient, ASCENDING

_client: MongoClient | None = None
_db = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    global _client, _db
    if _db is None:
        uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
        name = os.getenv("MONGO_DB", "api_deprecator")
        _client = MongoClient(uri)
        _db = _client[name]
    return _db


def init_db():
    db = get_db()
    db.providers.create_index([("name", ASCENDING)], unique=True)
    db.models.create_index([("provider", ASCENDING), ("name", ASCENDING)], unique=True)
    db.subscribers.create_index([("email", ASCENDING)], unique=True)
    db.check_log.create_index([("run_at", ASCENDING)])


def seed_from(catalog: dict):
    """Seed from {provider: {category: [model_name, ...]}}."""
    db = get_db()
    for provider, categories in catalog.items():
        db.providers.update_one(
            {"name": provider},
            {"$setOnInsert": {"name": provider}},
            upsert=True,
        )
        for category, names in categories.items():
            for name in names:
                db.models.update_one(
                    {"provider": provider, "name": name},
                    {
                        "$setOnInsert": {
                            "provider": provider,
                            "name": name,
                            "status": "unknown",
                            "last_checked": None,
                            "last_note": "",
                        },
                        "$set": {"category": category},
                    },
                    upsert=True,
                )


def reset_catalog(catalog: dict):
    """Wipe every model from providers in the catalog and re-seed fresh.

    Use this when seed_data.json has been edited and you want the DB to
    exactly match the file (otherwise stale entries from previous seeds
    linger because seed_from is insert-only).
    """
    db = get_db()
    providers = list(catalog.keys())
    db.models.delete_many({"provider": {"$in": providers}})
    db.check_log.delete_many({})
    seed_from(catalog)


def list_catalog():
    db = get_db()
    catalog = {}
    for prov in db.providers.find().sort("name", ASCENDING):
        models = list(db.models.find({"provider": prov["name"]}).sort("name", ASCENDING))
        for m in models:
            m["id"] = str(m["_id"])
            m.pop("_id", None)
            m.setdefault("category", "model")
        catalog[prov["name"]] = models
    return catalog


def models_for_provider(provider: str):
    return [
        {
            "id": m["_id"],
            "name": m["name"],
            "category": m.get("category", "model"),
            "status": m.get("status", "unknown"),
        }
        for m in get_db().models.find({"provider": provider})
    ]


def delete_model(model_id: str):
    get_db().models.delete_one({"_id": ObjectId(model_id)})


def delete_deprecated_for_provider(provider: str) -> int:
    res = get_db().models.delete_many({"provider": provider, "status": "deprecated"})
    return res.deleted_count


def add_model(provider: str, name: str, category: str = "model"):
    db = get_db()
    db.providers.update_one(
        {"name": provider}, {"$setOnInsert": {"name": provider}}, upsert=True
    )
    db.models.update_one(
        {"provider": provider, "name": name},
        {
            "$setOnInsert": {
                "provider": provider,
                "name": name,
                "status": "unknown",
                "last_checked": None,
                "last_note": "",
            },
            "$set": {"category": category or "model"},
        },
        upsert=True,
    )


def update_model_status(model_id, status: str, note: str = ""):
    get_db().models.update_one(
        {"_id": model_id if isinstance(model_id, ObjectId) else ObjectId(model_id)},
        {"$set": {"status": status, "last_checked": _now(), "last_note": note}},
    )


def add_subscriber(email: str):
    email = email.lower().strip()
    get_db().subscribers.update_one(
        {"email": email},
        {
            "$set": {"active": True},
            "$setOnInsert": {"email": email, "subscribed_at": _now()},
        },
        upsert=True,
    )


def remove_subscriber(email: str):
    get_db().subscribers.update_one(
        {"email": email.lower().strip()}, {"$set": {"active": False}}
    )


def active_subscribers():
    return [s["email"] for s in get_db().subscribers.find({"active": True})]


def log_run(provider: str, summary: str):
    get_db().check_log.insert_one({
        "run_at": _now(),
        "provider": provider,
        "summary": summary,
    })


def recent_logs(limit: int = 50):
    cur = get_db().check_log.find().sort("_id", -1).limit(limit)
    return [
        {"run_at": r["run_at"], "provider": r["provider"], "summary": r.get("summary", "")}
        for r in cur
    ]
