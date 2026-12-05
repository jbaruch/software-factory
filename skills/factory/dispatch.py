"""Decide worker routes with Jev, then launch via Rex.

Read one foreman-owned batch JSON object on stdin. Write one JSON line per
worker as it settles at the launch boundary. No files, accounts, or schedules
are configured by this command.
"""

from collections import Counter
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
# Re-evaluate on demand when changing the version or the routing question.
JEV_MODEL = "jev-1.14.0"
FIT_QUESTION = "worker-route-fit-v2"
QUESTION = "worker-route-v2"
MIN_PROBABILITY = 0.5
ROUTE_FIELDS = ("provider", "model", "thinking", "pool")
FIT_PROMPT = (
    "Can at least one listed route defensibly perform this worker role within verified included capacity? "
    "Look for a real missing or contradictory requirement, not a tie between routes. "
    "Missing comparative burn after reset is not disqualifying."
)
FIT_CRITERIA = {
    "true": "At least one listed model, thinking level, permissions and subscription can support the described task.",
    "false": "No listed route supports the task or there is material missing or contradictory evidence about every route.",
}
PROMPT = (
    "Select the best of these listed native worker routes. Match task demands to the least costly adequate model "
    "and effort. Prefer more available subscription runway and fewer already-assigned launches when fit is comparable. "
    "Use the described capabilities and give no provider a default priority. Missing measured burn immediately "
    "after a reset is not a deficit. If more than one route is defensible, choose one based on the observed factors."
)


class SelectorUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def native_argv(value):
    if not isinstance(value, list) or not value or not all(
        isinstance(arg, str) and "\0" not in arg for arg in value
    ) or not value[0]:
        raise ValueError("Supply each native command as a nonempty argv array")
    if Path(value[0]).name == "codex":
        boundary = min((value.index(token) for token in ("{brief}", "--") if token in value),
                       default=len(value))
        if value[1:2] != ["exec"] or "--ephemeral" not in value[2:boundary]:
            raise ValueError("Use codex exec with --ephemeral before the one-shot prompt")
    return value


def prepare(batch):
    pools = {}
    resets = {}
    for pool, quota in batch["subscriptions"].items():
        # v1.1 batches supplied only the native snapshot text.
        snapshot = quota if isinstance(quota, str) else quota["snapshot"]
        if not isinstance(snapshot, str) or not snapshot.strip():
            raise ValueError("Supply a native quota snapshot for each subscription")
        pools[pool] = snapshot
        reset = quota.get("reset_at") if isinstance(quota, dict) else None
        if reset is not None:
            try:
                cutoff = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                raise ValueError("Use an ISO 8601 quota reset time with its UTC offset") from None
            if cutoff.tzinfo is None:
                raise ValueError("Include the UTC offset in the quota reset time")
            resets[pool] = cutoff
            pools[pool] = f"{snapshot} Earliest displayed reset: {cutoff.isoformat()}."
    routes = batch["routes"]
    workers = batch["workers"]
    known = set()
    for key, route in routes.items():
        command = native_argv(route["argv"])
        if key == "not_sure" or command.count("{brief}") != 1:
            raise ValueError("Name each route and put one {brief} argument in its native command")
        if not all(isinstance(route[field], str) and route[field].strip()
                   for field in (*ROUTE_FIELDS, "fit")):
            raise ValueError("Include provider, model, thinking level, subscription, and fit for each route")
        if route["provider"] not in {"codex", "claude", "grok", "agy"} or (
            Path(command[0]).name != route["provider"]
        ):
            raise ValueError("Match the route's provider to its native executable")
        if not any("{model}" in arg for arg in command[1:]) or (
            route["thinking"] != "native-default" and
            not any("{thinking}" in arg for arg in command[1:])
        ):
            raise ValueError("Bind the native argv to the route's model and thinking level")
        if route["pool"] not in pools:
            raise ValueError("Supply quota evidence for the subscription of every eligible route")
    if not workers:
        raise ValueError("Supply at least one ready worker")
    for worker in workers:
        if not all(isinstance(worker[field], str) and worker[field].strip()
                   for field in ("id", "role", "description", "cwd")):
            raise ValueError("Supply the worker ID, role, description, and checkout")
        name = worker["id"]
        if name in known:
            raise ValueError("Use a unique ID for each worker")
        known.add(name)
        checkout = Path(worker["cwd"])
        if not checkout.is_absolute() or not checkout.is_dir():
            raise ValueError("Use an existing absolute checkout on the Rex host")
        if not isinstance(worker["routes"], list) or not all(
            isinstance(route, str) and route in routes for route in worker["routes"]
        ):
            raise ValueError("Use only known route IDs in each worker's eligible routes")
        brief = worker.get("brief", worker["description"])
        if not isinstance(brief, str) or not brief.strip() or "\0" in brief or "\0" in worker["role"]:
            raise ValueError("Supply a readable worker brief")
    return pools, resets, routes, workers


def probability(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("Invalid probability")
    return value


def select(key, worker, subscriptions, routes, assigned):
    options = {route: {field: routes[route][field] for field in (*ROUTE_FIELDS, "fit")}
               for route in worker["routes"]}
    pools = {option["pool"] for option in options.values()}
    questions = {FIT_QUESTION: {"type": "noul", "instructions": FIT_PROMPT, "criteria": FIT_CRITERIA}}
    if len(options) > 1:
        questions[QUESTION] = {"type": "choice", "instructions": PROMPT, "criteria": options}
    payload = {
        "model": JEV_MODEL,
        "state": {
            "role": worker["role"],
            "task": worker["description"],
            "subscriptions": {
                pool: {"snapshot": subscriptions[pool], "new_launches": assigned[pool]}
                for pool in sorted(pools)
            },
            "routes": options,
        },
        "questions": questions,
    }
    request = Request(JEV_ENDPOINT, json.dumps(payload).encode(), {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            result = json.load(response)
        answers = result["answers"]
        fit = answers[FIT_QUESTION]
        if result["model"] != JEV_MODEL or fit["type"] != "noul":
            raise ValueError("Unexpected model or suitability answer type")
        fit_score = probability(fit["noul"])
        if fit_score <= MIN_PROBABILITY:
            return None, None, fit_score, "Jev did not find a defensible eligible route"
        if len(options) == 1:
            return next(iter(options)), None, fit_score, None
        answer = answers[QUESTION]
        choice = answer["choice"]
        if answer["type"] != "choice" or not isinstance(choice, str) or choice not in options:
            raise ValueError("Invalid route choice")
        preference = probability(answer["probabilities"][choice])
        if preference <= MIN_PROBABILITY:
            return None, preference, fit_score, "Jev did not give any eligible route a majority probability"
        return choice, preference, fit_score, None
    except HTTPError as exc:
        code = exc.code
        exc.close()
        raise SelectorUnavailable(f"Jev HTTP {code}. Check the host credential, access, or quota") from None
    except (OSError, ValueError, TypeError, KeyError, HTTPException):
        # Provider diagnostics may contain the request or credential.
        raise SelectorUnavailable("Jev unavailable or returned an invalid answer. Check host access") from None


def current_routes(choices, routes, resets):
    now = datetime.now(timezone.utc)
    expired = {pool for pool, reset in resets.items() if reset <= now}
    return [route for route in choices if routes[route]["pool"] not in expired]


def dispatch(batch, session):
    pools, resets, routes, workers = prepare(batch)
    key = os.environ.get("TYPESAFE_API_KEY", "")
    problem = None if key.strip() and "\r" not in key and "\n" not in key else (
        "Supply TYPESAFE_API_KEY through the host secret store"
    )
    assigned: Counter[str] = Counter()
    rex_env = {name: value for name, value in os.environ.items() if name != "TYPESAFE_API_KEY"}
    for worker in workers:
        name = worker["id"]
        if worker["description"].strip().casefold() == name.strip().casefold():
            yield {"id": name, "status": "invalid_input",
                   "reason": "Use a short task description, not the assignment ID"}
            continue
        eligible = current_routes(worker["routes"], routes, resets)
        if not eligible:
            reason = ("Native quota readings passed their reset. Refresh before using those subscriptions."
                      if worker["routes"] else "No eligible worker route with verified headroom")
            yield {"id": name, "status": "not_sure", "reason": reason, "eligible_routes": eligible}
            continue
        choice, preference, fit, reason = None, None, None, problem
        if problem is None:
            try:
                choice, preference, fit, reason = select(key, {**worker, "routes": eligible}, pools, routes, assigned)
            except SelectorUnavailable as exc:
                problem = reason = str(exc)
        # A reset can occur while the selector is answering.
        eligible = current_routes(eligible, routes, resets)
        if choice is not None and choice not in eligible:
            choice, reason = None, "Selected quota reading reset before launch. Refresh it."
        if choice is None:
            yield {"id": name, "status": "not_sure", "reason": reason,
                   "probability": preference, "fit_probability": fit, "eligible_routes": eligible}
            continue
        route = routes[choice]
        brief = f"Role: {worker['role']}\n\n{worker.get('brief', worker['description'])}"
        command = [
            brief if part == "{brief}" else part.replace("{model}", route["model"]).replace(
                "{thinking}", route["thinking"]
            )
            for part in route["argv"]
        ]
        title = f"{route['provider']}/{route['model']} {route['thinking']} · {worker['role']} · {name}"
        launch = ["rex", "window", "new", "-s", session, "-c", worker["cwd"], "--shell=none",
                  "--focus=false", "--keep-open", "--json", title, "--", *command]
        result = {"id": name, "route": choice, "selector": JEV_MODEL, "probability": preference,
                  "fit_probability": fit,
                  **{field: route[field] for field in ROUTE_FIELDS}}
        # A failed creation response may still have opened a pane.
        assigned[route["pool"]] += 1
        try:
            output = subprocess.run(launch, capture_output=True, check=True, encoding="utf-8", env=rex_env)
            rex = json.loads(output.stdout)
            if not isinstance(rex, dict) or not rex.get("block_ids") or not rex.get("window_id"):
                raise ValueError("Missing Rex references")
        except (OSError, subprocess.SubprocessError, ValueError):
            yield {**result, "status": "launch_unverified",
                   "diagnostic": "Inspect the named Rex session before retrying this worker"}
        else:
            yield {**result, "status": "pane_opened", "rex": rex}


def main() -> int:
    session = os.environ.get("REX_SESSION")
    if not session:
        print("Run from the foreman's Rex session on the worker host", file=sys.stderr)
        return 2
    result_code = 0
    try:
        for item in dispatch(json.load(sys.stdin), session):
            print(json.dumps(item), flush=True)
            if item["status"] == "invalid_input":
                result_code = 2
            elif item["status"] != "pane_opened":
                result_code = max(result_code, 1)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        diagnostic = str(exc) if type(exc) is ValueError else "Repair the batch JSON"
        print(f"{diagnostic}. See the Factory model-selection reference.", file=sys.stderr)
        return 2
    if result_code:
        print("Repair invalid_input. Resolve not_sure with foreman judgment. Inspect launch_unverified before retrying.",
              file=sys.stderr)
    return result_code


if __name__ == "__main__":
    raise SystemExit(main())
