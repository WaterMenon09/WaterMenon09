#!/usr/bin/env python3
"""Generate dark_mode.svg / light_mode.svg for the profile README.

Fetches live stats from the GitHub GraphQL API (stdlib only) and renders a
neofetch-style card: Pac-Man chase ASCII art on the left, dotted-leader info
and stats on the right. Fails loudly on any fetch or render problem so CI
never commits a broken SVG.

Stats cover private repos too (owned, collaborator, and contributed-to), so the
token must be able to see them. This repo and its Actions logs are public, so
private repo names are never printed.

Usage:  GH_TOKEN=$(gh auth token) python3 generate.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from xml.dom.minidom import parseString
from xml.sax.saxutils import escape

# --- EDIT ME: profile content -------------------------------------------------

LOGIN = os.environ.get("USER_LOGIN", "WaterMenon09")
# Scanned first, so an upstream (not one of its forks) gets the credit for commits
# they share. Also the escape hatch for a repo the discovery queries can't see.
EXTRA_REPOS = ["lf-connectivity/maveric"]
# Repos carrying this topic are left out of Lines of Code (notes, data dumps) but
# still count as repos. A topic, not a name list, so private names stay out of here.
EXCLUDE_TOPIC = "profile-stats-exclude"
# NOTE: inert. GitHub's CommitAuthor gives `id` precedence over `emails`, so once
# fetch_repo_loc() passes a non-null author id the emails are ignored (verified:
# author:{id} and author:{id,emails} return identical history in every scanned repo).
# It's also redundant — menonpranto@gmail.com is a verified account email, so the id
# filter already includes every gmail-authored commit. Kept as a marker of intent; to
# make an email filter actually count, query author:{emails:...} WITHOUT an id and
# union results by commit oid.
EXTRA_AUTHOR_EMAILS = ["menonpranto@gmail.com"]  # inert — see note above

# --- Layout constants ----------------------------------------------------------

WIDTH, HEIGHT = 1000, 580
ART_X, INFO_X = 15, 385
Y0, PITCH = 35, 20
ROWS = 27
W = 62  # info column width in characters; all dot leaders right-align to this

# --- Palettes (GitHub-native colors) --------------------------------------------

DARK = {
    "bg": "#0d1117", "border": "#30363d", "fg": "#c9d1d9",
    "key": "#79c0ff", "value": "#a5d6ff", "cc": "#616e7f",
    "add": "#3fb950", "del": "#f85149",
    "pac": "#e3b341", "g1": "#ff7b72", "g2": "#f778ba",
    "g3": "#56d4dd", "g4": "#ffa657", "eye": "#e6edf3",
}
LIGHT = {
    "bg": "#ffffff", "border": "#d0d7de", "fg": "#24292f",
    "key": "#0969da", "value": "#0a3069", "cc": "#6e7781",
    "add": "#1a7f37", "del": "#cf222e",
    "pac": "#9a6700", "g1": "#cf222e", "g2": "#bf3989",
    "g3": "#1b7c83", "g4": "#bc4c00", "eye": "#57606a",
}

# --- ASCII art: Pac-Man chase ---------------------------------------------------
# Each row is a list of (class, text) segments. 27 rows, <= 36 visible chars.

GHOST_TOP = " .-'''-.  "
GHOST_UPR = "/       \\ "
GHOST_EYE = ("| ", "o   o", " | ")
GHOST_BODY = "|       | "
GHOST_HEM = "'\\/\\/\\/\\' "


def ghost_band(c_left, c_right, indent="       "):
    """Five rows of two side-by-side ghosts in the given color classes."""
    pad = [("fg", indent)]
    rows = [
        pad + [(c_left, GHOST_TOP), ("fg", " "), (c_right, GHOST_TOP)],
        pad + [(c_left, GHOST_UPR), ("fg", " "), (c_right, GHOST_UPR)],
        pad
        + [(c_left, GHOST_EYE[0]), ("eye", GHOST_EYE[1]), (c_left, GHOST_EYE[2])]
        + [("fg", " ")]
        + [(c_right, GHOST_EYE[0]), ("eye", GHOST_EYE[1]), (c_right, GHOST_EYE[2])],
        pad + [(c_left, GHOST_BODY), ("fg", " "), (c_right, GHOST_BODY)],
        pad + [(c_left, GHOST_HEM), ("fg", " "), (c_right, GHOST_HEM)],
    ]
    return rows


def build_art():
    rows = []
    rows.append([])  # 1
    rows.append([("pac", "        .--\"\"\"--.")])  # 2
    rows.append([("pac", "       /  o      \\")])  # 3
    rows.append([("pac", "      |      ,----'"), ("cc", "  . . . . .")])  # 4
    rows.append([("pac", "      |      '----."), ("cc", "  . . . . .")])  # 5
    rows.append([("pac", "       \\          /")])  # 6
    rows.append([("pac", "        '--...--'")])  # 7
    rows.append([])  # 8
    rows.append([("cc", "             .    .    .")])  # 9
    rows.append([])  # 10
    rows.extend(ghost_band("g1", "g2"))  # 11-15  Blinky, Pinky
    rows.append([])  # 16
    rows.extend(ghost_band("g3", "g4"))  # 17-21  Inky, Clyde
    rows.append([])  # 22
    rows.append([("cc", "     . . . . "), ("pac", "O"), ("cc", " . . . .")])  # 23
    rows.append([])  # 24
    rows.append([("pac", "            R E A D Y !")])  # 25
    rows.append([])  # 26
    rows.append([])  # 27
    assert len(rows) == ROWS, f"art has {len(rows)} rows, want {ROWS}"
    for r in rows:
        assert seg_len(r) <= 36, f"art row too wide: {seg_len(r)} {r}"
    return rows


# --- Info column builders --------------------------------------------------------


def seg_len(segs):
    return sum(len(t) for _, t in segs)


def kv(label, value, value_cls="value"):
    dots = W - len(label) - 1 - 2 - len(value)
    assert dots >= 2, f"line too long: {label}: {value} (over by {2 - dots})"
    return [
        ("key", label), ("fg", ":"),
        ("cc", " " + "." * dots + " "), (value_cls, value),
    ]


def cont(value):
    """Continuation line: value right-aligned to the shared right edge."""
    return [("fg", " " * (W - len(value))), ("value", value)]


def header(user, host):
    rule = W - len(user) - len(host) - 2
    return [("key", user), ("fg", "@"), ("key", host), ("cc", " " + "─" * rule)]


def section(title):
    return [("cc", "─ "), ("key", title), ("cc", " " + "─" * (W - len(title) - 3))]


def build_info(s):
    rows = [
        header("menon", "pranto"),
        kv("OS", "macOS, Ubuntu, Windows"),
        kv("Uptime", s["uptime"]),
        kv("Host", "Cloudly IO"),
        kv("Kernel", "AI RAN Engineer"),
        kv("IDE", "VS Code, Claude Code"),
        kv("Location", "Dhaka, Bangladesh (UTC+6)"),
        [],
        kv("OSS", "Maveric (Linux Foundation Connectivity)"),
        [],
        kv("Languages.Programming", "Python, C/C++, Java, JavaScript, SQL"),
        kv("Languages.ML", "PyTorch, TensorFlow, scikit-learn,"),
        cont("Stable-Baselines3, GPyTorch"),
        kv("Languages.Agents", "LangGraph, LangChain, MCP, RAG, pgvector"),
        kv("Languages.Infra", "FastAPI, Kafka, Docker, Kubernetes, AWS,"),
        cont("PostgreSQL, Redis, Prometheus"),
        kv("Domain", "O-RAN, 3GPP, Bayesian digital twins, RL/PPO"),
        [],
        section("Contact"),
        kv("Email", "menonpranto@gmail.com"),
        kv("LinkedIn", "in/menon-pranto-9789871a1"),
        kv("LeetCode", "WaterMenon"),
        kv("Web", "watermenon09.github.io/Personal-Portfolio"),
        [],
        section("GitHub Stats"),
        stats_row(s),
        loc_row(s),
    ]
    assert len(rows) == ROWS, f"info has {len(rows)} rows, want {ROWS}"
    for r in rows:
        assert seg_len(r) <= W, f"info row too wide ({seg_len(r)}): {r}"
    return rows


def stats_row(s):
    left = [
        ("key", "Repos"), ("fg", ":"), ("cc", " .... "),
        ("value", str(s["repos"])),
        ("fg", " {"), ("key", "Contributed"), ("fg", ": "),
        ("value", str(s["contributed"])), ("fg", "} | "),
        ("key", "Contributions"), ("fg", ":"),
    ]
    contribs = f"{s['contributions']:,}"
    dots = W - seg_len(left) - 2 - len(contribs)
    assert dots >= 2
    return left + [("cc", " " + "." * dots + " "), ("value", contribs)]


def loc_row(s):
    net, add, dele = f"{s['net']:,}", f"{s['additions']:,}", f"{s['deletions']:,}"
    left = [("key", "Lines of Code"), ("fg", ":")]
    tail_len = len(net) + len(" ( ") + len(add) + 2 + len(", ") + len(dele) + 2 + len(" )")
    dots = W - seg_len(left) - 2 - tail_len
    assert dots >= 2
    return left + [
        ("cc", " " + "." * dots + " "), ("value", net),
        ("fg", " ( "), ("add", add + "++"), ("fg", ", "),
        ("del", dele + "--"), ("fg", " )"),
    ]


# --- Uptime ----------------------------------------------------------------------


def format_uptime(created_at, now):
    years = now.year - created_at.year
    months = now.month - created_at.month
    days = now.day - created_at.day
    if days < 0:
        months -= 1
        prev_month_end = now.replace(day=1) - timedelta(days=1)
        days += prev_month_end.day
    if months < 0:
        years -= 1
        months += 12

    def unit(n, word):
        return f"{n} {word}" + ("" if n == 1 else "s")

    return ", ".join([unit(years, "year"), unit(months, "month"), unit(days, "day")])


# --- GitHub GraphQL client ---------------------------------------------------------

API = "https://api.github.com/graphql"


class GqlError(RuntimeError):
    """A failed GraphQL call, with the structured fields that are safe to print for a
    private repo: the HTTP status and GraphQL error type codes, never upstream text."""

    def __init__(self, msg, status=None, types=()):
        super().__init__(msg)
        self.status = status
        self.types = tuple(types)


def _is_rate_limit(e, detail):
    """True only for a genuine rate-limit 403. GitHub overloads 403 for credential
    and SSO failures too, so the status code alone can't tell them apart."""
    if e.code != 403:
        return False
    if e.headers.get("x-ratelimit-remaining") == "0":
        return True
    low = detail.lower()
    return "rate limit" in low or "abuse" in low


def _credential_help(e, detail):
    """Actionable guidance for a 401/403 credential failure, tailored to CI vs local
    so the message names the credential that actually needs fixing."""
    lines = [detail]
    sso = e.headers.get("X-GitHub-SSO")
    if sso:
        # Print only the directive, never the full value: it carries org ids and an
        # authorization nonce, and unlike ACCESS_TOKEN it is not a registered secret,
        # so Actions would not mask it in the public run log.
        lines.append(
            f"The token is not SSO-authorized for an org it needs (X-GitHub-SSO: "
            f"{sso.split(';')[0].strip()}). Open it at https://github.com/settings/tokens "
            "and use 'Configure SSO' > Authorize."
        )
    elif e.code == 401:
        lines.append("Bad credentials — the token is expired, revoked, or malformed.")
    else:
        lines.append("Forbidden — the token is likely missing a scope (needs: repo, read:user).")

    if os.environ.get("GITHUB_ACTIONS"):
        repo = os.environ.get("GITHUB_REPOSITORY") or f"{LOGIN}/{LOGIN}"
        lines.append(
            "This is CI, so the credential is the ACCESS_TOKEN secret. Rotate it with:\n"
            f"  gh secret set ACCESS_TOKEN --repo {repo}\n"
            "Do NOT delete the secret to 'fix' this. The workflow's "
            "`secrets.ACCESS_TOKEN || secrets.GITHUB_TOKEN` fallback fires only when the secret is "
            "absent or empty, never when it is expired — and GITHUB_TOKEN cannot see private "
            "contributed-to repos, so deleting it turns the build green while understating stats."
        )
    else:
        lines.append(
            "Running locally, so this is your CLI session, not the ACCESS_TOKEN secret: "
            "re-run `gh auth login`, then GH_TOKEN=$(gh auth token) python3 generate.py"
        )
    return "\n".join(lines)


def gql(query, variables=None):
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(
            API,
            data=payload,
            headers={
                "Authorization": f"bearer {os.environ['GH_TOKEN']}",
                "Content-Type": "application/json",
                "User-Agent": f"{LOGIN}-profile-readme",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            if e.code in (401, 403) and not _is_rate_limit(e, detail):
                # Credential problem, never transient — retrying re-sends a dead token.
                # 403 lands here too, because GitHub overloads it for missing scopes and
                # SSO-unauthorized tokens as well as for rate limits — a plausible failure
                # right after rotating a PAT, since the stats read private CloudlyIO repos.
                # Reporting any of those as "rate limited" sends the next maintainer down
                # the wrong path. (Note: GraphQL primary rate limits arrive as 200 + an
                # `errors` array, not 403, so they never reach this branch at all.)
                raise GqlError(f"HTTP {e.code} — {_credential_help(e, detail)}", e.code) from e
            if e.code in (403, 429):
                # Primary rate limits carry no Retry-After (that's a secondary-limit
                # signal), so surface the x-ratelimit-* headers as well.
                raise GqlError(
                    f"rate limited ({e.code}), Retry-After={e.headers.get('Retry-After')}, "
                    f"remaining={e.headers.get('x-ratelimit-remaining')}, "
                    f"reset={e.headers.get('x-ratelimit-reset')}: {detail}",
                    e.code,
                ) from e
            last_err = GqlError(f"HTTP {e.code}: {detail}", e.code)
        except urllib.error.URLError as e:
            last_err = GqlError(f"network error: {e}")
        else:
            if body.get("errors"):
                raise GqlError(
                    f"GraphQL errors: {json.dumps(body['errors'])[:1000]}",
                    types=sorted({str(err.get("type")) for err in body["errors"]}),
                )
            if body.get("data") is None:
                raise GqlError(f"empty GraphQL data: {json.dumps(body)[:500]}")
            return body["data"]
        time.sleep(2 ** (attempt + 1))
    raise last_err


REPO_FRAGMENT = """
fragment Repo on Repository {
  nameWithOwner
  isPrivate
  isFork
  repositoryTopics(first: 20) { nodes { topic { name } } }
}
"""

BOOTSTRAP_QUERY = """
query($login: String!) {
  user(login: $login) {
    id
    createdAt
    contributionsCollection { contributionYears }
    repositories(first: 100, ownerAffiliations: OWNER, isFork: false) {
      totalCount
      nodes { ...Repo }
    }
    collaborated: repositories(first: 100, ownerAffiliations: [COLLABORATOR, ORGANIZATION_MEMBER]) {
      totalCount
      nodes { ...Repo }
    }
    # "recently contributed to" per GitHub: a rolling window, so only a discovery source,
    # never the Contributed count itself (that fell 10 -> 9 as old repos aged out)
    repositoriesContributedTo(
      first: 100,
      contributionTypes: [COMMIT, PULL_REQUEST, REPOSITORY, PULL_REQUEST_REVIEW],
      includeUserRepositories: false
    ) {
      totalCount
      nodes { ...Repo }
    }
  }
}
""" + REPO_FRAGMENT

# all-time, unlike repositoriesContributedTo: keeps a PR-only repo counted after it ages out
PR_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    pullRequests(first: 100, after: $cursor) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes { repository { ...Repo } }
    }
  }
}
""" + REPO_FRAGMENT

LOC_QUERY = """
query($owner: String!, $name: String!, $authorId: ID!, $emails: [String!], $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef {
      target {
        ... on Commit {
          # id takes precedence over emails server-side; $emails is inert here (see EXTRA_AUTHOR_EMAILS)
          history(first: 100, author: {id: $authorId, emails: $emails}, after: $cursor) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes { oid additions deletions parents { totalCount } }
          }
        }
      }
    }
  }
}
"""


def is_own(full_name):
    return full_name.split("/")[0].lower() == LOGIN.lower()


def fetch_contributions(years):
    """All-time contributions as GitHub counts them for the profile heatmap
    (commits + PRs + issues + reviews), summed over calendar-year windows, plus
    every repo committed to in those windows. GitHub hides private repos from
    that list (they land in restrictedContributionsCount), so it mostly finds
    public OSS repos contributed to by PR without collaborator access."""
    aliases = []
    for y in years:
        aliases.append(
            f'y{y}: contributionsCollection('
            f'from: "{y}-01-01T00:00:00Z", to: "{y + 1}-01-01T00:00:00Z")'
            " { contributionCalendar { totalContributions }"
            " commitContributionsByRepository(maxRepositories: 100) { repository { ...Repo } } }"
        )
    query = (
        'query($login: String!) { user(login: $login) { ' + " ".join(aliases) + " } }"
        + REPO_FRAGMENT
    )
    data = gql(query, {"login": LOGIN})
    years_data = data["user"].values()
    total = sum(v["contributionCalendar"]["totalContributions"] for v in years_data)
    repos = [r["repository"] for v in years_data for r in v["commitContributionsByRepository"]]
    return total, repos


def fetch_pr_repos():
    """The repo of every pull request ever opened, one entry per PR."""
    repos = []
    cursor = None
    while True:
        prs = gql(PR_QUERY, {"login": LOGIN, "cursor": cursor})["user"]["pullRequests"]
        repos += [pr["repository"] for pr in prs["nodes"]]
        if not prs["pageInfo"]["hasNextPage"]:
            assert len(repos) == prs["totalCount"], f"got {len(repos)} of {prs['totalCount']} PRs"
            return repos
        cursor = prs["pageInfo"]["endCursor"]


def fetch_repo_loc(full_name, author_id, seen):
    """Author-filtered additions/deletions on the default branch. Skips merge commits,
    whose additions are the whole merged diff (other people's code), and any commit
    already counted in another repo (forks and mirrors share history)."""
    owner, name = full_name.split("/")
    additions = deletions = commits = merges = dupes = 0
    cursor = None
    while True:
        data = gql(
            LOC_QUERY,
            {
                "owner": owner, "name": name, "authorId": author_id,
                "emails": EXTRA_AUTHOR_EMAILS, "cursor": cursor,
            },
        )
        repo = data["repository"]
        if repo is None:
            raise RuntimeError(f"repository {full_name} not found")
        ref = repo["defaultBranchRef"]
        if ref is None:  # empty repository
            return 0, 0, 0, 0, 0
        history = ref["target"]["history"]
        for node in history["nodes"]:
            if node["parents"]["totalCount"] > 1:
                merges += 1
            elif node["oid"] in seen:
                dupes += 1
            else:
                seen.add(node["oid"])
                additions += node["additions"]
                deletions += node["deletions"]
                commits += 1
        if not history["pageInfo"]["hasNextPage"]:
            return additions, deletions, commits, merges, dupes
        cursor = history["pageInfo"]["endCursor"]


def fetch_stats():
    data = gql(BOOTSTRAP_QUERY, {"login": LOGIN})
    user = data["user"]
    created_at = datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00"))
    for key in ("repositories", "collaborated", "repositoriesContributedTo"):
        n = user[key]["totalCount"]
        assert n <= 100, f"{key} has {n} entries; paginate before trusting the first 100"

    contributions, committed_to = fetch_contributions(
        user["contributionsCollection"]["contributionYears"]
    )
    recent = user["repositoriesContributedTo"]["nodes"]
    pr_repos = fetch_pr_repos()

    # Insertion order is scan order, and a shared commit is credited to the first repo
    # that has it, so EXTRA_REPOS (upstreams) go first and setdefault keeps them there.
    targets = {name: {"private": False, "fork": False, "excluded": False} for name in EXTRA_REPOS}
    for node in (
        user["repositories"]["nodes"] + user["collaborated"]["nodes"]
        + recent + committed_to + pr_repos
    ):
        topics = {t["topic"]["name"] for t in node["repositoryTopics"]["nodes"]}
        targets.setdefault(node["nameWithOwner"], {
            "private": node["isPrivate"], "fork": node["isFork"],
            "excluded": EXCLUDE_TOPIC in topics,
        })

    # A fork never counts as a contributed repo: its shared work belongs to the upstream.
    def counts(name):
        return not is_own(name) and not targets[name]["fork"]

    contributed = {n["nameWithOwner"] for n in recent + committed_to + pr_repos}
    contributed = {name for name in contributed if counts(name)}
    additions = deletions = 0
    seen = set()
    private_n = excluded_n = 0
    print(f"{'repository':<52} {'adds':>9} {'dels':>9} {'commits':>7} {'merges':>6} {'dupes':>5}")
    for full_name, t in targets.items():
        label = full_name
        if t["private"]:
            private_n += 1
            label = f"(private repo {private_n})"
        if t["excluded"]:
            excluded_n += 1
            continue
        try:
            a, d, c, m, dup = fetch_repo_loc(full_name, user["id"], seen)
        except RuntimeError as e:
            if not (t["private"] and os.environ.get("GITHUB_ACTIONS")):
                raise
            # The Actions log is public, and upstream text can echo the private name in
            # forms a find-and-replace misses (cut by gql's truncation, re-cased). Keep
            # only structured fields and drop the original; a local run shows it in full.
            status = getattr(e, "status", None)
            hint = {401: "token expired or revoked: rotate ACCESS_TOKEN",
                    403: "token lacks access: missing scope, org SSO, or rate limit"}
            raise RuntimeError(
                f"{label}: LOC query failed (HTTP {status or '-'}, "
                f"GraphQL types {list(getattr(e, 'types', ())) or '-'}); "
                f"{hint.get(status, 'details withheld from the public log')}. "
                "Run GH_TOKEN=$(gh auth token) python3 generate.py locally for the full message."
            ) from None
        additions += a
        deletions += d
        # dupes count too: a non-fork mirror's commits are the user's even when the
        # LOC was already credited to the repo it mirrors
        if (c or dup) and counts(full_name):
            contributed.add(full_name)
        print(f"{label:<52} {a:>9,} {d:>9,} {c:>7,} {m:>6,} {dup:>5,}")
    print(f"skipped {excluded_n} repo(s) tagged {EXCLUDE_TOPIC}")

    now = datetime.now(timezone.utc)
    return {
        "repos": user["repositories"]["totalCount"],
        "private_repos": sum(n["isPrivate"] for n in user["repositories"]["nodes"]),
        "contributed": len(contributed),
        "contributions": contributions,
        "additions": additions,
        "deletions": deletions,
        "net": additions - deletions,
        "uptime": format_uptime(created_at, now),
    }


# --- SVG rendering ------------------------------------------------------------------


def render_svg(art, info, pal):
    style = "\n".join(
        f"    .{cls} {{fill: {color};}}"
        for cls, color in pal.items()
        if cls not in ("bg", "border", "fg")
    )
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        'font-family="ConsolasFallback,Consolas,Menlo,monospace" font-size="16px">',
        "  <style>",
        "    @font-face {",
        "      font-family: 'ConsolasFallback';",
        "      src: local('Consolas');",
        "      font-display: swap;",
        "      size-adjust: 109%;",
        "    }",
        style,
        "    text, tspan {white-space: pre;}",
        "  </style>",
        f'  <rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{HEIGHT - 1}" rx="15" '
        f'fill="{pal["bg"]}" stroke="{pal["border"]}"/>',
    ]
    for x, rows in ((ART_X, art), (INFO_X, info)):
        parts.append(f'  <text x="{x}" y="{Y0}" fill="{pal["fg"]}">')
        for i, segs in enumerate(rows):
            if not segs:
                continue
            y = Y0 + i * PITCH
            inner = "".join(
                escape(text) if cls == "fg"
                else f'<tspan class="{cls}">{escape(text)}</tspan>'
                for cls, text in segs
            )
            parts.append(f'    <tspan x="{x}" y="{y}">{inner}</tspan>')
        parts.append("  </text>")
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def main():
    if not os.environ.get("GH_TOKEN"):
        sys.exit("GH_TOKEN is not set")

    stats = fetch_stats()
    print()
    for k in ("repos", "private_repos", "contributed", "contributions",
              "additions", "deletions", "net", "uptime"):
        print(f"{k:>13}: {stats[k] if not isinstance(stats[k], int) else format(stats[k], ',')}")

    # sanity gate: a structurally-valid-but-empty result must never overwrite good SVGs
    assert stats["repos"] > 0 and stats["contributions"] > 0 and stats["additions"] > 0
    # A token that can't see private repos (ACCESS_TOKEN missing, so GITHUB_TOKEN is used,
    # or a PAT without `repo`) still returns valid public-only numbers. Fail instead of
    # quietly shrinking the card.
    assert stats["private_repos"] > 0, (
        "no private repos visible: the token can't see private repos, so every stat "
        "would be public-only. Check the ACCESS_TOKEN secret (classic PAT: repo, read:user)."
    )

    art = build_art()
    info = build_info(stats)
    for path, pal in (("dark_mode.svg", DARK), ("light_mode.svg", LIGHT)):
        svg = render_svg(art, info, pal)
        assert len(svg) > 5000, f"{path} suspiciously small"
        parseString(svg)  # raises on malformed XML
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(svg)
        os.replace(tmp, path)
        print(f"wrote {path} ({len(svg):,} bytes)")


if __name__ == "__main__":
    main()
