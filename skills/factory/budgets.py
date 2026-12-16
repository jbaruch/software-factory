"""Read the host's spend and quota budgets: ~/.config/software-factory/budgets.json.

Factory owns the format; the operator writes the file by hand, and the cost reviewer and the health board's Spend
page read it. Schema version 1, one JSON object:

    {
      "schema_version": 1,
      "currency": "USD",
      "monthly": {"x-api": 100, "gcp": 50},
      "quota": {"claude": {"window": "weekly", "percent": 60}}
    }

- `currency`: the ISO 4217 code every `monthly` amount is in.
- `monthly`: provider -> the most the shipped software may spend in one calendar month, a number >= 0.
- `quota`: optional; provider -> the share of one subscription window (`session`, `weekly` or `monthly`) the shipped
  software may use, a `percent` from 0 to 100. Included quota is not billed per call, so a money budget cannot bound it.
- Provider keys are lowercase words joined by hyphens, such as `x-api`, `github-actions`.
- A provider missing from `monthly` and `quota` has no budget. The file holds no secrets; keep it at mode 0600 because
  it reveals spending.

`load()` returns the validated object. A missing file means no budgets. A malformed file or a version other than 1
raises BudgetError naming what to fix, never an empty result. Command line: `budgets.py [PATH]` prints the
validated JSON; exit 0 when valid or absent (prints `{}`), 1 when malformed.
"""

import json
from pathlib import Path
import re
import sys

PATH = Path.home() / ".config/software-factory/budgets.json"
SCHEMA_VERSION = 1
WINDOWS = ("session", "weekly", "monthly")
PROVIDER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class BudgetError(ValueError):
    pass


def amount(value):
    return type(value) in (int, float) and value >= 0 and value == value and value != float("inf")


def validate(data):
    """Return the budgets object if it follows schema version 1; raise BudgetError naming the first problem."""
    if not isinstance(data, dict):
        raise BudgetError("Make budgets.json one JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise BudgetError(f"Set schema_version to {SCHEMA_VERSION}; this reader accepts no other version")
    unknown = set(data) - {"schema_version", "currency", "monthly", "quota"}
    if unknown:
        raise BudgetError(f"Remove the unknown keys {sorted(unknown)}")
    if not isinstance(data.get("currency"), str) or not re.fullmatch(r"[A-Z]{3}", data["currency"]):
        raise BudgetError("Set currency to a three-letter ISO 4217 code, such as USD")
    monthly = data.get("monthly")
    if not isinstance(monthly, dict):
        raise BudgetError("Give monthly as an object of provider -> amount per calendar month")
    for provider, value in monthly.items():
        if not PROVIDER.fullmatch(provider):
            raise BudgetError(f"Name the provider {provider!r} in lowercase words joined by hyphens")
        if not amount(value):
            raise BudgetError(f"Give monthly.{provider} as a number of {data['currency']} at least 0")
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
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise BudgetError(f"Make {path} readable ({exc.strerror})") from None
    try:
        data = json.loads(text)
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
