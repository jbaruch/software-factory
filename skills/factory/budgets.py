"""Read the host's one spend and quota budgets file: ~/.config/budgets/budgets.json.

Every reader uses this one file and nobody keeps a copy (operator ruling, 2026-12-16): Factory's cost reviewer, the
health board's Spend page, and NanoClaw's /limits, which mounts ~/.config/budgets read-only into its VM. The
directory holds only this file, so mounting it exposes nothing else. Factory owns the format; the operator writes
the file by hand. Schema version 3, one JSON object:

    {
      "schema_version": 3,
      "currency": "USD",
      "providers": {
        "x-api": {"monthly": 100, "reset_day": 15, "timezone": "America/Chicago", "enforced": true,
                  "since": "2026-12-23"},
        "typesafe": {"monthly": 20, "per_request": 0.002},
        "github-actions": {"monthly": 0}
      },
      "quota": {"claude": {"window": "weekly", "percent": 60}}
    }

- `currency`: the ISO 4217 code every amount is in.
- `providers`: provider -> its budget:
  - `monthly`: the most the shipped software may spend in one billing period, a number >= 0.
  - `reset_day` (optional, default 1): the day of the month the period starts, 1-31; a month without that day
    resets on its last day. Omit it for the calendar month.
  - `timezone` (optional, default UTC): the IANA zone in which the period resets.
  - `per_request` (optional): the estimated cost of one request, for providers measured by request count rather
    than by a bill, such as typesafe, google-maps, openai and tomtom.
  - `enforced` (optional boolean, default false; version 2): true when the provider itself stops spending at
    `monthly`, as with a hard limit set in its console or a free tier that refuses requests past its quota; false or
    absent when nothing stops it and only the readers watch the budget. Readers draw capped and uncapped budgets
    differently and alert on uncapped overspend.
  - `since` (optional, version 3): the date, `YYYY-MM-DD` in the provider's `timezone`, on which the operator set
    its current `monthly` and `enforced`. The period that holds `since` also holds spend under the earlier budget,
    so readers do not read an enforced overrun in that period as a cap that differs from the file; they judge the
    cap from the next period on. Uncapped overspend is overspend in every period.
- `quota` (optional): provider -> the share of one subscription window (`session`, `weekly` or `monthly`) the
  shipped software may use, a `percent` from 0 to 100. Included quota is not billed per call, so money cannot bound it.
- Provider keys are lowercase words joined by hyphens. In use: x-api, gcp, xai, typesafe, github-actions,
  github-copilot, google-maps, openai, tomtom. A provider with no entry has no budget.
- The file holds no secrets. Keep it at mode 0600 because it reveals spending, owned by the user whose readers mount it.

Versions: 1 is the shape without `enforced` or `since`, and 2 the shape without `since`; both stay valid. To move a
file up, add the new keys where they apply and set `schema_version`; there is nothing else to convert. Every reader
must accept a version before a file says it. NanoClaw's /limits has its own parser, so it must be updated too.

`load()` returns the validated object. A missing file means no budgets. A malformed file or a version other than 1, 2
or 3 raises BudgetError naming what to fix, never an empty result. Command line: `budgets.py [PATH]` prints the
validated JSON; exit 0 when valid or absent (prints `{}`), 1 when malformed.
"""

from datetime import date
import json
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PATH = Path.home() / ".config/budgets/budgets.json"
SCHEMA_VERSIONS = (1, 2, 3)
WINDOWS = ("session", "weekly", "monthly")
PROVIDER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class BudgetError(ValueError):
    pass


def amount(value):
    return type(value) in (int, float) and value >= 0 and value != float("inf")


def zone(name):
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        # A zone directory such as "America" is not a zone; reading it raises an OSError.
        return False
    return True


def day(value):
    if not (isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def provider_budget(provider, budget, currency, version):
    where = f"providers.{provider}"
    if not PROVIDER.fullmatch(provider):
        raise BudgetError(f"Name the provider {provider!r} in lowercase words joined by hyphens")
    if not isinstance(budget, dict):
        raise BudgetError(f"Give {where} as an object with at least monthly")
    if "enforced" in budget and version < 2:
        raise BudgetError(f"Set schema_version to 2 to use {where}.enforced")
    if "since" in budget and version < 3:
        raise BudgetError(f"Set schema_version to 3 to use {where}.since")
    unknown = set(budget) - {"monthly", "reset_day", "timezone", "per_request", "enforced", "since"}
    if unknown:
        raise BudgetError(f"Remove the unknown keys {sorted(unknown)} from {where}")
    if not amount(budget.get("monthly")):
        raise BudgetError(f"Give {where}.monthly as a number of {currency} at least 0")
    if "reset_day" in budget and (type(budget["reset_day"]) is not int or not 1 <= budget["reset_day"] <= 31):
        raise BudgetError(f"Give {where}.reset_day as a day of the month from 1 to 31")
    if "timezone" in budget and not (isinstance(budget["timezone"], str) and zone(budget["timezone"])):
        raise BudgetError(f"Give {where}.timezone as an IANA zone, such as America/Chicago")
    if "per_request" in budget and not amount(budget["per_request"]):
        raise BudgetError(f"Give {where}.per_request as a number of {currency} at least 0")
    if "enforced" in budget and type(budget["enforced"]) is not bool:
        raise BudgetError(f"Give {where}.enforced as true or false")
    if "since" in budget and not day(budget["since"]):
        raise BudgetError(f"Give {where}.since as a real date written YYYY-MM-DD, such as 2026-12-23")


def validate(data):
    """Return the budgets object if it follows schema version 1, 2 or 3; raise BudgetError naming the first problem."""
    if not isinstance(data, dict):
        raise BudgetError("Make budgets.json one JSON object")
    version = data.get("schema_version")
    if type(version) is not int or version not in SCHEMA_VERSIONS:
        raise BudgetError("Set schema_version to 1, 2 or 3; this reader accepts no other version")
    unknown = set(data) - {"schema_version", "currency", "providers", "quota"}
    if unknown:
        raise BudgetError(f"Remove the unknown keys {sorted(unknown)}")
    if not isinstance(data.get("currency"), str) or not re.fullmatch(r"[A-Z]{3}", data["currency"]):
        raise BudgetError("Set currency to a three-letter ISO 4217 code, such as USD")
    providers = data.get("providers")
    if not isinstance(providers, dict):
        raise BudgetError("Give providers as an object of provider -> budget")
    for provider, budget in providers.items():
        provider_budget(provider, budget, data["currency"], version)
    quota = data.get("quota", {})
    if not isinstance(quota, dict):
        raise BudgetError("Give quota as an object of provider -> {window, percent}")
    for provider, limit in quota.items():
        if not PROVIDER.fullmatch(provider):
            raise BudgetError(f"Name the provider {provider!r} in lowercase words joined by hyphens")
        if (not isinstance(limit, dict) or set(limit) != {"window", "percent"} or limit["window"] not in WINDOWS
                or not amount(limit["percent"]) or limit["percent"] > 100):
            raise BudgetError(f"Give quota.{provider} as {{\"window\": one of {list(WINDOWS)}, \"percent\": 0-100}}")
    return data


def load(path=PATH):
    """The validated budgets, or {} when the file does not exist."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise BudgetError(f"Make {path} readable ({exc.strerror})") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise BudgetError(f"Save {path} as UTF-8 text") from None
    except ValueError as exc:
        raise BudgetError(f"Repair the JSON in {path}: {exc}") from None
    return validate(data)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1:
        print("usage: budgets.py [PATH]", file=sys.stderr)
        return 2
    try:
        print(json.dumps(load(Path(args[0]) if args else PATH)))
    except BudgetError as exc:
        print(f"{exc}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
