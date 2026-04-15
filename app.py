"""Flask app: catalog UI, subscribe, manual run trigger."""

from __future__ import annotations

import logging
import os
import re

from dotenv import load_dotenv
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, url_for

load_dotenv()

from db import (
    add_model,
    add_subscriber,
    active_subscribers,
    delete_deprecated_for_provider,
    delete_model,
    init_db,
    list_catalog,
    recent_logs,
    seed_from,
)
from seed_data import CATALOG
from scheduler import run_weekly_job, start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "dev-secret")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def require_admin():
    token = (request.headers.get("X-Admin-Token")
             or request.form.get("admin_token")
             or request.args.get("admin_token"))
    expected = os.getenv("ADMIN_TOKEN", "")
    if not expected or token != expected:
        abort(403, description="Invalid admin token")


@app.route("/")
def index():
    catalog = list_catalog()
    order = {"deprecated": 0, "unreachable": 1, "unknown": 2, "active": 3}
    counts = {}
    for prov, models in catalog.items():
        models.sort(key=lambda m: (order.get(m.get("status", "unknown"), 9), m["name"].lower()))
        c = {"active": 0, "deprecated": 0, "unreachable": 0, "unknown": 0}
        for m in models:
            c[m.get("status", "unknown")] = c.get(m.get("status", "unknown"), 0) + 1
        counts[prov] = c
    return render_template(
        "index.html",
        catalog=catalog,
        counts=counts,
        subscribers=active_subscribers(),
        logs=recent_logs(20),
    )


@app.route("/subscribe", methods=["POST"])
def subscribe():
    email = (request.form.get("email") or "").strip()
    if not EMAIL_RE.match(email):
        flash("Invalid email", "error")
        return redirect(url_for("index"))
    add_subscriber(email)
    flash(f"Subscribed {email}", "ok")
    return redirect(url_for("index"))


@app.route("/admin/models/<model_id>/delete", methods=["POST"])
def admin_delete_model(model_id):
    require_admin()
    delete_model(model_id)
    flash("Model deleted", "ok")
    return redirect(url_for("index"))


@app.route("/admin/providers/<provider>/delete-deprecated", methods=["POST"])
def admin_delete_deprecated(provider):
    require_admin()
    n = delete_deprecated_for_provider(provider)
    flash(f"Deleted {n} deprecated model(s) from {provider}", "ok")
    return redirect(url_for("index"))


@app.route("/admin/models/add", methods=["POST"])
def admin_add_model():
    require_admin()
    provider = (request.form.get("provider") or "").strip().lower()
    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "model").strip().lower()
    if not provider or not name:
        flash("Provider and name required", "error")
        return redirect(url_for("index"))
    add_model(provider, name, category)
    flash(f"Added {name} ({category}) to {provider}", "ok")
    return redirect(url_for("index"))


@app.route("/admin/run-now", methods=["POST"])
def admin_run_now():
    require_admin()
    results = run_weekly_job()
    return jsonify({"ok": True, "results": [
        {"provider": r["provider"],
         "active": len(r["active"]),
         "deprecated": len(r["deprecated"]),
         "unreachable": len(r["unreachable"])}
        for r in results
    ]})


def bootstrap():
    init_db()
    seed_from(CATALOG)


bootstrap()

if os.getenv("ENABLE_SCHEDULER", "1") == "1":
    start_scheduler()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5001")), debug=False)
