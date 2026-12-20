"""Extract a single authorized account locally from an HA portfolio file copy."""
import argparse
import json
from pathlib import Path


def select_portfolio(source, user_id):
    if source.get("key") != "investment.portfolios" or source.get("version") != 1:
        raise ValueError("Expected a version 1 investment.portfolios file")
    users = source["data"]["users"]
    if not isinstance(users, dict) or user_id not in users:
        raise ValueError("No matching Home Assistant user in this file")
    user = users[user_id]
    portfolio = {
        key: user[key] for key in (
            "base_currency", "holdings", "category_expenses", "holding_providers", "language",
            "privacy_controls_enabled", "incognito", "incognito_reveal_seconds",
            "indication_preferences"
        ) if key in user
    }
    if "indication_preferences" in portfolio:
        portfolio["indication_preferences"] = {
            k: v for k, v in portfolio["indication_preferences"].items()
            if k not in {"mode", "ai_task_entity_id", "ai_agent_id", "existing_cash"}
        }
    return {"format": "investments.android.v1", "portfolio": portfolio}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="Local copy of .storage/investment.portfolios")
    parser.add_argument("user_id", help="Your exact HA user ID")
    parser.add_argument("output", type=Path, help="A new private JSON file")
    args = parser.parse_args()
    try:
        record = select_portfolio(json.loads(args.file.read_bytes()), args.user_id)
        content = json.dumps(record, allow_nan=False)
        import os
        with open(args.output, "x", encoding="utf-8",
                  opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
            stream.write(content)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))
