"""Read the local native catalogs and included quota for one refill."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from select import select
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class Unavailable(Exception):
    pass


def output(argv, cwd, env, stdin=None):
    return subprocess.run(
        argv, cwd=cwd, env=env, input=stdin, text=True, capture_output=True, check=True, timeout=12,
    ).stdout


# Window periods the native panels name but do not state: Claude's session lasts five hours, and every weekly window
# seven days. Codex states its own period in minutes.
SESSION_HOURS = 5
WEEK_HOURS = 7 * 24
# A reset may sit up to a minute past one period from now because native panels round it to the minute.
RESET_SLACK = timedelta(minutes=1)


def consistent(pools, now):
    """Refuse a reading whose reset is further away than its window's period: its burn-down would be wrong."""
    for quota in pools.values():
        for item in quota["windows"]:
            reset = datetime.fromisoformat(item["reset_at"].replace("Z", "+00:00"))
            if reset > now + timedelta(hours=item["period_hours"]) + RESET_SLACK:
                raise Unavailable(f"native quota window {item['name']} resets further away than its period")


def window(name, remaining, reset, period_hours):
    """Return one quota window. Its burn-down needs the reset and period, so a reading without them is unusable."""
    if type(remaining) not in (int, float) or not 0 <= remaining <= 100:
        raise Unavailable("native quota percentage was out of range")
    if type(period_hours) not in (int, float) or period_hours <= 0:
        raise Unavailable("native quota window period was not reported")
    try:
        instant = datetime.fromisoformat(reset.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise Unavailable("native quota reset was not an ISO timestamp") from exc
    if instant.tzinfo is None:
        raise Unavailable("native quota reset did not include an offset")
    return {"name": name, "remaining_pct": remaining, "reset_at": reset, "period_hours": period_hours}


def unix_reset(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def pool(label, windows):
    if not windows:
        raise Unavailable("native included quota not reported")
    return {"snapshot": label, "windows": windows}


# Quota belongs to the account, not to a checkout, so every native quota view opens in this one Factory folder,
# whatever checkout the foreman is in. The operator trusts it once in each CLI that asks (#375).
QUOTA_WORKSPACE = Path.home() / ".local/state/software-factory/claude-usage-workspace"


def usage_panel(binary, provider, cwd, env, session, read, flags=()):
    new = json.loads(output(
        ["rex", "window", "new", "-s", session, "-c", cwd, "--shell=none", "--focus=false",
         "--keep-open", "--json", f"{provider} native quota", "--", binary, *flags], cwd, env,
    ))
    window_id = new["window_id"]
    try:
        block, = new["block_ids"]
        target = ["-s", session, "-b", block]
        deadline = time.monotonic() + 12
        sent = entered = False
        while time.monotonic() < deadline:
            screen = output(["rex", "capture", *target, "--trim", "--unwrap"], cwd, env)
            if "Do you trust the contents" in screen or "Yes, I trust this folder" in screen:
                raise Unavailable(f"{cwd} is not trusted; run {provider} there once and trust the folder to read its "
                                  "native quota")
            if entered:
                reading = read(screen)
                if reading:
                    return reading
            elif re.search(r"(?m)^\s*(?:│\s*)?❯", screen):
                if re.search(r"(?m)^\s*(?:│\s*)?❯[^\n]*\/usage", screen):
                    output(["rex", "send-key", *target, "enter"], cwd, env)
                    entered = True
                elif not sent:
                    output(["rex", "send", *target, "/usage"], cwd, env)
                    sent = True
            time.sleep(0.15)
        raise Unavailable("native /usage did not return a recognized reading")
    finally:
        output(["rex", "window", "close", "-s", session, window_id], cwd, env)


def panel_reset(value, formats, now, horizon, local=False):
    """Decode the exact native reset fields, not free-form time expressions."""
    # Current-year host-clock assumption approved for these native provider fields:
    # https://github.com/jbaruch/software-factory/pull/326#issuecomment-7449739425
    # Bounded parser assumptions contract: https://github.com/jbaruch/coding-policy/pull/933
    for fmt in formats:
        has_date = "%d" in fmt
        # A reset that names its year needs no guess.
        guess_year = has_date and "%Y" not in fmt
        try:
            parsed = (datetime.strptime(f"{value} {now.year}", f"{fmt} %Y")
                      if guess_year else datetime.strptime(value, fmt))
        except ValueError:
            continue
        if guess_year:
            if now.month == 12 and parsed.month == 1:
                parsed = parsed.replace(year=now.year + 1)
        elif not has_date:
            parsed = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if parsed < now:
                parsed += timedelta(days=1)
        reset = parsed.astimezone() if local else parsed.replace(tzinfo=now.tzinfo)
        return reset.isoformat() if now < reset <= now + horizon else None
    return None


def grok_reading(screen, now=None):
    fields = re.search(
        r"^[ \t│]*Weekly limit \(([^)\n]+)\)[ \t│]*\n"
        r"(?:[ \t│]*\n){0,2}[ \t│█░]*(\d{1,3}(?:\.\d+)?)%[ \t│]*\n"
        r"(?:[ \t│]*\n){0,2}[ \t│]*Resets:[ \t]+([A-Za-z]+ \d{1,2}, \d{1,2}:\d{2})[ \t│]*$",
        screen, re.MULTILINE,
    )
    if not fields:
        return None
    clock = datetime.now().astimezone() if now is None else now
    when = panel_reset(fields[3], ("%B %d, %H:%M",), clock, timedelta(days=8), local=now is None)
    if when is None:
        return None
    return pool(f"Native Grok included weekly quota ({fields[1]})", [
        window("weekly", 100 - float(fields[2]), when, WEEK_HOURS),
    ])


def claude_reading(screen, now=None):
    matches = re.findall(
        r"^[ \t]*(Current session|Current week \((?:all models|[A-Za-z]+)\))[ \t]*\n"
        # Claude Code 2.1.345 appends "· day N of 7" after the zone; nothing else may follow it.
        r"[^\n]*?\b(\d+(?:\.\d+)?)% used[ \t]*\n[ \t]*Resets ([^\n(]+)\(([^)\n]+)\)(?:[ \t]*·[ \t]*day \d+ of \d+)?[ \t]*$",
        screen, re.MULTILINE,
    )
    windows = {}
    for name, used, clock, zone_name in matches:
        zone = ZoneInfo(zone_name)
        current = datetime.now(zone) if now is None else now.astimezone(zone)
        clock = clock.strip().replace(" at ", " ")
        horizon = timedelta(hours=6) if name == "Current session" else timedelta(days=8)
        reset = panel_reset(clock, (
            # Claude Code 2.1.352 names the year: "Jan 2, 2027 at 4pm".
            "%b %d, %Y %I:%M%p", "%b %d, %Y %I%p", "%b %d %I:%M%p", "%b %d %I%p", "%I:%M%p", "%I%p",
        ), current, horizon)
        if reset is None:
            return None
        windows[name] = window(name, 100 - float(used), reset,
                               SESSION_HOURS if name == "Current session" else WEEK_HOURS)
    return windows if "Current week (all models)" in windows else None


def claude(binary, cwd, env, session):
    request = {"type": "control_request", "request_id": "catalog", "request": {"subtype": "initialize"}}
    auth = json.loads(output([binary, "auth", "status", "--json"], cwd, env))
    if auth.get("authMethod") != "claude.ai" or auth.get("apiProvider") != "firstParty":
        raise Unavailable("not a Claude subscription login")
    with TemporaryDirectory(prefix="factory-claude-catalog-", dir=env.get("MINI_SCRATCH")) as scratch:
        result = output([binary, "-p", *NO_CHROME, "--input-format", "stream-json", "--output-format", "stream-json",
                         "--verbose", "--no-session-persistence"], scratch, env, json.dumps(request) + "\n")
    models = next((row["response"]["response"]["models"] for row in map(json.loads, result.splitlines())
                   if row.get("type") == "control_response"
                   and row["response"].get("request_id") == "catalog"), [])
    windows = usage_panel(binary, "claude", cwd, env, session, claude_reading, NO_CHROME)
    common = [windows[key] for key in ("Current session", "Current week (all models)") if key in windows]
    pools = {"claude": pool("Native Claude subscription quota", common)}
    found = []
    for model in models:
        name = model["value"]
        if name not in ("haiku", "sonnet", "opus", "fable"):
            continue
        limit = f"Current week ({name.capitalize()})"
        if name == "fable" and limit not in windows:
            continue
        group = name if limit in windows else "claude"
        if limit in windows:
            pools[group] = pool(f"Native Claude subscription quota including {name}", [*common, windows[limit]])
        found.extend((name, effort, group, model.get("description") or model["displayName"])
                     for effort in model.get("supportedEffortLevels", []) if effort in ("low", "medium", "high", "xhigh"))
    for quota in pools.values():
        quota["shared_pool"] = "claude"
    return pools, found


def grok(binary, cwd, env, session):
    catalog = output([binary, "models"], cwd, env)
    if "logged in with grok.com" not in catalog:
        raise Unavailable("not a Grok subscription login")
    quota = usage_panel(binary, "grok", cwd, env, session, grok_reading)
    models = re.findall(r"(?m)^\s*[*-]\s+(grok-[\w.-]+)(?:\s|$)", catalog)
    return {"grok": quota}, [(name, effort, "grok", name) for name in models for effort in ("low", "high")]


def agy(binary, cwd, env, _session):
    catalog = output([binary, "models"], cwd, env)
    usage = json.loads(output([binary, "usage", "--json"], cwd, env))
    if usage.get("status") != "SUCCESS" or usage.get("num_turns") != 0:
        raise Unavailable("native included Gemini quota not reported")
    quotas = re.findall(r"(?m)^Gemini Models\tWeekly Limit Remaining\t([\d.]+)%\t([^\t\n]+)$",
                        usage["response"])
    if len(quotas) != 1:
        raise Unavailable("cannot match the native Gemini quota group")
    remaining, reset = quotas[0]
    models = []
    for line in catalog.splitlines():
        name, sep, label = line.partition("\t")
        match = re.fullmatch(r"gemini-[\w.-]+-(low|medium|high|xhigh)", name)
        if sep and match:
            models.append((name, match[1], "gemini", label))
    return {"gemini": pool("Native Antigravity Gemini weekly quota", [
        window("weekly", float(remaining), reset, WEEK_HOURS),
    ])}, models


def codex(binary, cwd, env, _session):
    commands = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "factory", "version": "1.0"}}},
        {"method": "initialized"}, {"id": 2, "method": "model/list", "params": {"limit": 50}},
        {"id": 3, "method": "account/rateLimits/read"},
    ]
    # Keep stdin open until async native replies have arrived.
    with subprocess.Popen([binary, "app-server", "--listen", "stdio://"], cwd=cwd, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write("".join(json.dumps(command) + "\n" for command in commands).encode())
            proc.stdin.flush()
            deadline = time.monotonic() + 10
            data, replies = b"", {}
            while 2 not in replies or 3 not in replies:
                if not select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise Unavailable("native Codex metadata timed out")
                more = os.read(proc.stdout.fileno(), 65536)
                if not more:
                    raise Unavailable("native Codex metadata closed before replying")
                data += more
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    response = json.loads(line)
                    if response.get("id") in (2, 3):
                        replies[response["id"]] = response["result"]
                if time.monotonic() >= deadline:
                    raise Unavailable("native Codex metadata timed out")
        finally:
            proc.kill()
    limits = replies[3]["rateLimitsByLimitId"]
    if set(limits) != {"codex"}:
        raise Unavailable("cannot match multiple native Codex quota groups to the current catalog")
    quota = pool("Native Codex subscription quota", [
        window(f"{entry['windowDurationMins']}m", 100 - entry["usedPercent"], unix_reset(entry["resetsAt"]),
               entry["windowDurationMins"] / 60)
        for key in ("primary", "secondary") if (entry := limits["codex"].get(key))
    ])
    models = [(model["id"], effort["reasoningEffort"], "codex", model.get("description") or model["displayName"])
              for model in replies[2]["data"] if not model.get("hidden")
              for effort in model["supportedReasoningEfforts"]
              if effort["reasoningEffort"] in ("low", "medium", "high", "xhigh")]
    return {"codex": quota}, models


PROVIDERS = ("codex", "claude", "grok", "agy")
# Every provider offers every access level, each in this order.
ACCESS_LEVELS = ("read", "write", "read-shell", "write-shell")
# Claude in Chrome, when enabled in the user's settings, opens pages in the shared default browser.
NO_CHROME = ("--no-chrome",)
# Jev's description for each native catalog model, ranked from the ledger in references/model-ledger.md.
# Models not listed keep their native catalog description.
FITS = {
    "gpt-6.3-astra": "Strongest overall model available, ahead of Claude Opus 5.5, Claude Fable 5.2 and Gemini 4 Neon "
                     "on professional work, agentic coding, code migration and research benchmarks. Lowest cost per "
                     "task at medium effort.",
    "fable": "Close second to gpt-6.3-astra overall, and slightly ahead of it on general intelligence and frontier "
             "agentic coding benchmarks. Best computer use. Highest cost per task.",
    "gpt-6.2-astra": "Previous-generation complex coding model, superseded by gpt-6.3-astra. Third tier overall, "
                     "below Claude Fable.",
    "opus": "Strong complex coding and knowledge work, ranked below gpt-6.3-astra and Claude Fable overall and near "
            "gpt-6.2-astra. Ties Claude Fable on terminal coding.",
    "gpt-6.2-sol": "Fast, efficient coding model for everyday work, near Claude Opus and Sonnet on general intelligence.",
    "gpt-6-astra": "Older complex coding model, near gpt-6.2-sol. Prefer gpt-6.3-astra.",
    "sonnet": "Efficient model close to Claude Opus on knowledge work and science reasoning, at lower cost.",
    "gemini-4-hydrogen": "Google's fast everyday model, mid-tier on intelligence and quick per task. Gemini 4 Neon is "
                         "not offered here.",
    "gpt-6.1-terra": "Efficient model for visual understanding and computer use, below the Sol and Astra models on "
                     "general intelligence.",
    "grok-4.7": "xAI's current model with a 500K-token context, strong on legal and electronics tasks, behind the "
                "OpenAI and Claude flagships on coding.",
    "grok-4.7-build-fast": "Same model as grok-4.7 at about twice the output speed, for latency-sensitive coding.",
    "haiku": "Fastest Claude model for short, simple tasks, well below Sonnet on hard reasoning.",
    "gpt-6-luna": "Fast, affordable model for easy tasks.",
    "gpt-6.1-sol": "Previous-generation everyday coding model, superseded by gpt-6.2-sol.",
    "gpt-6-sol": "Legacy everyday coding model, superseded by gpt-6.2-sol.",
    "grok-4.6": "Previous xAI model, superseded by grok-4.7.",
    "grok-4.5": "Legacy xAI model, superseded by grok-4.7.",
    "gpt-5.6-luna": "Legacy fast model, far below current models. Prefer gpt-6-luna.",
}


# The ledger's top two models. Public, owner-attributed work goes only to these, at medium effort or higher.
STRONGEST = ("gpt-6.3-astra", "fable")
STRONG_EFFORTS = ("medium", "high", "xhigh")
# Capability tier of each current model, 1 to 5, from the model ledger (operator-approved cut, 2026-12-16). Jev asks
# for a tier; a route is adequate at that tier or above. Superseded and legacy models have no tier and are not
# offered; add a new catalog model here once the ledger ranks it.
TIERS = {
    "fable": 5, "gpt-6.3-astra": 5,
    "opus": 4, "gpt-6.2-astra": 4,
    "gpt-6.2-sol": 3, "sonnet": 3,
    "gemini-4-hydrogen": 2, "grok-4.7": 2, "grok-4.7-build-fast": 2,
    "gpt-6-luna": 1, "haiku": 1,
}
EFFORTS = ("low", "medium", "high", "xhigh")


def model_tier(name):
    """Return a catalog model's capability tier, ignoring an Antigravity effort suffix, or None when untiered."""
    return TIERS.get(name) or TIERS.get(re.sub(r"-(?:low|medium|high|xhigh)$", "", name))


def model_fit(name: str, label: str) -> str:
    """Return the ledger fit for a catalog model, ignoring an Antigravity effort suffix."""
    return FITS.get(name) or FITS.get(re.sub(r"-(?:low|medium|high|xhigh)$", "", name), label)


def profiles(provider, binary):
    if provider == "codex":
        # Codex reads and edits through its shell tool as well as native tools.
        base = [binary, "exec", "--ephemeral", "--model", "{model}", "-c", "model_reasoning_effort={thinking}"]
        # "-" reads the brief from stdin, keeping it out of the process command line.
        # Codex reads through its shell, so a reader keeps the shell inside a read-only sandbox, which refuses every
        # write (verified on codex-cli 0.178.0).
        yield "read", [*base, "--sandbox", "read-only", "-"]
        # A file-only writer loses both shell tools and edits through apply_patch inside the workspace sandbox.
        yield "write", [*base, "--sandbox", "workspace-write", "--disable", "shell_tool", "--disable", "unified_exec",
                        "-"]
        # Shell reviewers and writers run like the foreman: no sandbox or approval prompts.
        unconfined = [*base, "--dangerously-bypass-approvals-and-sandbox", "-"]
        yield "read-shell", unconfined
        yield "write-shell", unconfined
    elif provider == "claude":
        # Print mode reads the brief from stdin when no prompt argument is given.
        base = [binary, "-p", *NO_CHROME, "--model", "{model}", "--effort", "{thinking}"]
        # Project settings only, so the checkout's CLAUDE.md rules load (an empty source list drops them too,
        # verified on Claude Code 2026-12-17), with every hook disabled and no MCP servers: hooks and connectors
        # would act outside the file-only tool lists, which no project allow rule can widen.
        isolated = [*base, "--strict-mcp-config", "--setting-sources", "project", "--settings",
                    '{"disableAllHooks": true}']
        yield "read", [*isolated, "--permission-mode", "dontAsk", "--tools", "Read,Glob,Grep"]
        yield "write", [*isolated, "--permission-mode", "acceptEdits", "--tools", "Read,Glob,Grep,Edit,Write"]
        # Shell reviewers and writers run like the foreman: no sandbox or approval prompts.
        yield "read-shell", [*base, "--dangerously-skip-permissions"]
        yield "write-shell", [*base, "--dangerously-skip-permissions"]
    elif provider == "grok":
        base = [binary, "--model", "{model}", "--reasoning-effort", "{thinking}"]
        # Grok reaches MCP servers through its use_tool meta-tool unless they are denied.
        yield "read", [*base, "--permission-mode", "dontAsk", "--deny", "mcp__*", "--disable-web-search",
                       "--no-subagents", "-p"]
        # A file-only writer: edits and writes are approved, the shell is denied, and every tool that can start a
        # command is removed (verified on grok 1.0.112; a headless run refuses anything left needing approval).
        yield "write", [*base, "--permission-mode", "default", "--allow", "Edit", "--allow", "Write",
                        "--deny", "Bash", "--deny", "mcp__*",
                        "--disallowed-tools", "run_terminal_cmd,run_terminal_command,monitor,workflow",
                        "--disable-web-search", "--no-subagents", "-p"]
        unconfined = [*base, "--permission-mode", "bypassPermissions", "--sandbox", "disabled", "-p"]
        yield "read-shell", unconfined
        yield "write-shell", unconfined
    elif provider == "agy":
        base = [binary, "--model", "{model}", "--effort", "{thinking}",
                "--settings", '{"useG1Credits":false}',
                "--print-timeout", "180s", "--output-format", "json"]
        # Antigravity has no verified stdin prompt, so its brief stays an argument.
        yield "read", [*base, "--sandbox", "-p", "{brief}"]
        yield "write", [*base, "--sandbox", "--mode", "accept-edits", "-p", "{brief}"]
        # Shell reviewers and writers run like the foreman: no terminal sandbox or approval prompts (verified on
        # agy 1.5.30).
        unconfined = [*base, "--dangerously-skip-permissions", "-p", "{brief}"]
        yield "read-shell", unconfined
        yield "write-shell", unconfined


PROVIDERS = ("codex", "claude", "grok", "agy")


def discover(session, accesses, env):
    try:
        QUOTA_WORKSPACE.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reason = f"cannot create the quota folder {QUOTA_WORKSPACE} ({exc.strerror}); make it a writable directory"
        return {}, {}, {provider: reason for provider in PROVIDERS}
    cwd = str(QUOTA_WORKSPACE)
    subscriptions, routes, unavailable = {}, {}, {}

    def probe(provider, collect):
        binary = shutil.which(provider, path=env.get("PATH"))
        if binary is None:
            return provider, {}, {}, "native executable not installed"
        commands = {access: argv for access, argv in profiles(provider, binary) if access in accesses}
        if not commands:
            return provider, {}, {}, None
        try:
            pools, models = collect(binary, cwd, env, session)
            consistent(pools, datetime.now(timezone.utc))
            options = {
                f"{provider}/{name}/{effort}/{access}": {
                    "provider": provider, "model": name, "thinking": effort, "pool": f"{provider}/{group}",
                    "fit": model_fit(name, label), "access": access, "argv": argv,
                }
                for name, effort, group, label in models for access, argv in commands.items()
            }
            if not options:
                raise Unavailable("no native models in the verified launch profiles")
            return provider, {f"{provider}/{name}": value for name, value in pools.items()}, options, None
        except Unavailable as exc:
            return provider, {}, {}, str(exc)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, ZoneInfoNotFoundError):
            return provider, {}, {}, "native model or quota query returned no usable reading"

    with ThreadPoolExecutor(max_workers=4) as executor:
        for provider, pools, options, error in executor.map(
            lambda pair: probe(*pair), zip(PROVIDERS, (codex, claude, grok, agy)),
        ):
            subscriptions.update(pools)
            routes.update(options)
            if error:
                unavailable[provider] = error
    return subscriptions, routes, unavailable
