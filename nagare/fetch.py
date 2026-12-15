"""Fetch the activity snapshot nagare draws from, via the GitHub GraphQL API.

GITHUB_TOKEN=... python -m nagare.fetch <login> -o snapshot.json
GITHUB_TOKEN=... python -m nagare.fetch <login> --from 2025-01-01 --to 2025-03-31

The default is the rolling year up to today; --from and --to pick a past
range instead, at most one year long (GitHub's limit).

With the workflow's built-in token only public activity is visible. A personal
token with read:user also counts private contributions; private repository
names are never written to the snapshot.

Per-repository commits come as one node per active day, at most 100 per
request. The year is fetched in windows shorter than 100 days, so no
repository can overflow a page and every active day is kept.
"""

import argparse
import datetime as dt
import json
import os
import urllib.request

WINDOW_DAYS = 73          # 5 windows per year, each < 100 days
MIN_RANGE_DAYS = 28       # shorter than this there is no river to draw

CALENDAR_QUERY = """
query($login: String!, $from: DateTime, $to: DateTime) {
  user(login: $login) {
    login
    repositories(first: 100, ownerAffiliations: OWNER, isFork: false, privacy: PUBLIC,
                 orderBy: {field: STARGAZERS, direction: DESC}) {
      nodes { stargazerCount }
    }
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar { weeks { contributionDays { date contributionCount } } }
      restrictedContributionsCount
      totalCommitContributions
      totalIssueContributions
      totalPullRequestContributions
      totalPullRequestReviewContributions
      totalRepositoryContributions
    }
  }
  viewer {
    login
    repositories(privacy: PRIVATE, ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]) { totalCount }
  }
}
"""

COMMITS_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      commitContributionsByRepository(maxRepositories: 100) {
        repository { databaseId name isPrivate }
        contributions(first: 100, orderBy: {field: OCCURRED_AT, direction: DESC}) {
          nodes { occurredAt commitCount }
        }
      }
    }
  }
}
"""


def graphql(token: str, query: str, variables: dict) -> dict:
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.load(r)
    if body.get("errors"):
        raise SystemExit(f"GitHub API error: {body['errors']}")
    return body["data"]


def windows(end: dt.datetime, days=365, size=WINDOW_DAYS):
    start = end - dt.timedelta(days=days)
    out = []
    while start < end:
        stop = min(start + dt.timedelta(days=size), end)
        out.append((start, stop))
        start = stop
    return out


def range_windows(first: dt.date, last: dt.date, size=WINDOW_DAYS):
    """Whole-day windows covering first to last, both included."""
    out = []
    while first <= last:
        stop = min(first + dt.timedelta(days=size - 1), last)
        out.append((dt.datetime.combine(first, dt.time.min), dt.datetime.combine(stop, dt.time(23, 59, 59))))
        first = stop + dt.timedelta(days=1)
    return out


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_commits(window_results) -> list:
    """Combine per-window commitContributionsByRepository lists into one per repo."""
    repos = {}
    for result in window_results:
        for item in result["contributionsCollection"]["commitContributionsByRepository"]:
            repo = item["repository"]
            r = repos.setdefault(repo["databaseId"], {
                "id": repo["databaseId"],
                "name": None if repo["isPrivate"] else repo["name"],
                "days": {},
            })
            for n in item["contributions"]["nodes"]:
                day = n["occurredAt"][:10]
                r["days"][day] = r["days"].get(day, 0) + n["commitCount"]
    out = []
    for r in repos.values():
        days = [{"date": d, "count": c} for d, c in sorted(r["days"].items())]
        out.append({
            "id": r["id"],
            "name": r["name"],
            "contributions": sum(d["count"] for d in days),
            "last_contribution": days[-1]["date"] if days else None,
            "days": days,
        })
    out.sort(key=lambda r: -r["contributions"])
    return out


def snapshot(calendar_user: dict, window_results: list) -> dict:
    cc = calendar_user["contributionsCollection"]
    days = [{"date": d["date"], "count": d["contributionCount"]}
            for w in cc["contributionCalendar"]["weeks"] for d in w["contributionDays"]]
    today = dt.date.today().isoformat()
    days = [d for d in days if d["date"] <= today]
    return {
        "login": calendar_user["login"],
        "observed_on": days[-1]["date"] if days else today,
        "days": days,
        "repos": merge_commits(window_results),
        "stars": sum(n["stargazerCount"] for n in calendar_user["repositories"]["nodes"]),
    }


def year_after(d: dt.date) -> dt.date:
    """The same day a year later; 29 February moves to 1 March."""
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return dt.date(d.year + 1, 3, 1)


def check_range(first: dt.date, last: dt.date | None, today: dt.date) -> dt.date:
    """The last day to fetch, or a clear error when first to last cannot be drawn.

    A range runs from first to last, both included, and last defaults to today.
    It may cover at most one year (2025-01-01 to 2025-12-31), the most GitHub
    returns in one query, and at least MIN_RANGE_DAYS up to today; days after
    today are left out.
    """
    if first > today:
        raise SystemExit(f"from {first} is in the future")
    if last and last < first:
        raise SystemExit(f"to {last} is before from {first}")
    limit = year_after(first) - dt.timedelta(days=1)
    if (last or today) > limit:
        if last:
            raise SystemExit(f"{first} to {last} is longer than a year, the most GitHub returns at once: "
                             f"end it by {limit}")
        raise SystemExit(f"from {first} to today is longer than a year, the most GitHub returns at once: "
                         f"set to as well, {limit} at the latest")
    last = min(last or today, today)
    n = (last - first).days + 1
    if n < MIN_RANGE_DAYS:
        raise SystemExit(f"{first} to {last} covers {n} day{'s' * (n != 1)} up to today; "
                         f"a range needs at least {MIN_RANGE_DAYS}")
    return last


def fetch(token: str, login: str, first: dt.date | None = None, last: dt.date | None = None) -> dict:
    """The rolling year up to now, or the days from first to last (default today) when first is given."""
    if first:
        last = check_range(first, last, dt.date.today())
        spans = range_windows(first, last)
        bounds = {"from": iso(spans[0][0]), "to": iso(spans[-1][1])}
    else:
        spans = windows(dt.datetime.now(dt.timezone.utc).replace(microsecond=0))
        bounds = {}
    data = graphql(token, CALENDAR_QUERY, {"login": login, **bounds})
    calendar = data["user"]
    cc = calendar["contributionsCollection"]
    v = data.get("viewer") or {}
    viewer = v.get("login", "?")
    kind = ("classic" if token.startswith("ghp_") else "fine-grained" if token.startswith("github_pat_")
            else "actions" if token.startswith("ghs_") else "other")
    private_repos = (v.get("repositories") or {}).get("totalCount", 0)
    print(f"token: {kind}, {private_repos} private repositories visible")
    print(f"reading as {viewer}: {cc['totalCommitContributions']} commits, "
          f"{cc['totalPullRequestContributions']} PRs, {cc['totalIssueContributions']} issues, "
          f"{cc['totalPullRequestReviewContributions']} reviews, {cc['totalRepositoryContributions']} repos created, "
          f"{cc['restrictedContributionsCount']} private contributions hidden from this token")
    results = [graphql(token, COMMITS_QUERY, {"login": login, "from": iso(a), "to": iso(b)})["user"]
               for a, b in spans]
    snap = snapshot(calendar, results)
    snap["private_contributions"] = cc["restrictedContributionsCount"]
    if first:
        snap["from"] = first.isoformat()
    return snap


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("login")
    ap.add_argument("-o", "--output", default="snapshot.json")
    ap.add_argument("--from", dest="first", type=dt.date.fromisoformat, metavar="YYYY-MM-DD",
                    help="first day to draw (default: the rolling year up to today)")
    ap.add_argument("--to", dest="last", type=dt.date.fromisoformat, metavar="YYYY-MM-DD",
                    help="last day to draw, with --from (default: today)")
    a = ap.parse_args()
    if a.last and not a.first:
        ap.error("--to needs --from")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        raise SystemExit("set GITHUB_TOKEN")
    snap = fetch(token, a.login, a.first, a.last)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(snap, f, indent=1)
    print(f"{a.output}: {len(snap['repos'])} repos, {sum(d['count'] for d in snap['days'])} contributions")


if __name__ == "__main__":
    main()
