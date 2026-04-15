"""Loads the categorized catalog from seed_data.json."""

import json
import os

_HERE = os.path.dirname(__file__)

with open(os.path.join(_HERE, "seed_data.json")) as f:
    CATALOG = json.load(f)  # {provider: {category: [model_name, ...]}}
