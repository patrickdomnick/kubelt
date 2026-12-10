"""GitHub: unread notifications, failed workflow runs (24 h) and Projects v2 status columns.

Needs a classic PAT in GITHUB_TOKEN with the scopes ``notifications``, ``repo`` (private repos'
Actions) and ``read:project``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .base import Source, SourceError, slug

PROJECT_QUERY = """
query($login: String!, $number: Int!, $field: String!, $cursor: String) {
  owner: %s(login: $login) {
    projectV2(number: $number) {
      title
      field(name: $field) { ... on ProjectV2SingleSelectField { options { name } } }
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isArchived
          content { __typename }
          fieldValueByName(name: $field) { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        }
      }
    }
  }
}
"""

MAX_PAGES = 10


class GitHubSource(Source):
    name = "github"
    default_interval = 120.0

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.require('token', 'GITHUB_TOKEN')}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "kublet-hub",
        }

    @property
    def api(self) -> str:
        return str(self.cfg.get("api_url", "https://api.github.com")).rstrip("/")

    async def poll(self) -> None:
        headers = self._headers()
        errors: list[str] = []
        for step in (self._notifications, self._failed_runs, self._projects):
            try:
                await step(headers)
            except SourceError as exc:
                errors.append(str(exc))
        if errors:
            raise SourceError("; ".join(errors))

    async def _notifications(self, headers: dict[str, str]) -> None:
        items: list[dict[str, Any]] = []
        url: str | None = f"{self.api}/notifications?per_page=50"
        for _ in range(MAX_PAGES):
            if url is None:
                break
            async with self.http.get(url, headers=headers) as r:
                if r.status >= 400:
                    raise SourceError(f"notifications: HTTP {r.status}")
                items.extend(await r.json(content_type=None))
                nxt = r.links.get("next")
                url = str(nxt["url"]) if nxt else None
        unread = [n for n in items if n.get("unread", True)]
        self.publish("github.notifications", len(unread), label="GitHub", unit="")
        self.publish_list(
            "github.notifications",
            "Notifications",
            [
                {"text": f"{n['repository']['name']}: {n['subject']['title']}",
                 "status": "warn" if n.get("reason") in ("review_requested", "assign", "mention") else "ok"}
                for n in unread
            ],
        )

    async def _failed_runs(self, headers: dict[str, str]) -> None:
        repos = [str(r) for r in self.cfg.get("repos") or []]
        if not repos:
            return
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items: list[dict[str, str]] = []
        total = 0
        for repo in repos:
            data = await self.get_json(
                f"{self.api}/repos/{repo}/actions/runs",
                params={"status": "failure", "created": f">={since}", "per_page": "50"},
                headers=headers,
            )
            runs = data.get("workflow_runs") or []
            total += len(runs)
            short = repo.split("/")[-1]
            self.publish(f"github.{slug(short)}.failed", len(runs), label=f"{short} failed",
                         status="alert" if runs else "ok")
            for run in runs:
                items.append({"text": f"{short}: {run.get('name')} ({run.get('head_branch')})",
                              "status": "alert"})
        self.publish("github.failed_runs", total, label="Failed runs", status="alert" if total else "ok")
        self.publish_list("github.failed_runs", "Failed runs 24h", items)

    async def _projects(self, headers: dict[str, str]) -> None:
        for proj in self.cfg.get("projects") or []:
            await self._project(headers, proj)

    async def _project(self, headers: dict[str, str], proj: dict[str, Any]) -> None:
        owner_type = "organization" if str(proj.get("owner_type", "user")).startswith("org") else "user"
        field = str(proj.get("field", "Status"))
        kinds = set(proj.get("include") or ["Issue"])
        name = slug(proj.get("name") or f"project-{proj['number']}")
        counts: dict[str, int] = {}
        options: list[str] = []
        title = proj.get("title")
        cursor = None
        for _ in range(MAX_PAGES):
            payload = {
                "query": PROJECT_QUERY % owner_type,
                "variables": {"login": proj["owner"], "number": int(proj["number"]), "field": field,
                              "cursor": cursor},
            }
            async with self.http.post(f"{self.api}/graphql", json=payload, headers=headers) as r:
                if r.status >= 400:
                    raise SourceError(f"project {name}: HTTP {r.status}")
                body = await r.json(content_type=None)
            if body.get("errors"):
                raise SourceError(f"project {name}: {body['errors'][0].get('message')}")
            project = ((body.get("data") or {}).get("owner") or {}).get("projectV2")
            if project is None:
                raise SourceError(f"project {name}: not found")
            title = title or project.get("title")
            options = [o["name"] for o in ((project.get("field") or {}).get("options") or [])]
            for node in project["items"]["nodes"]:
                content = node.get("content") or {}
                if node.get("isArchived") or content.get("__typename") not in kinds:
                    continue
                column = (node.get("fieldValueByName") or {}).get("name") or "No Status"
                counts[column] = counts.get(column, 0) + 1
            page = project["items"]["pageInfo"]
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        columns = [str(c) for c in (proj.get("columns") or options or sorted(counts))][:4]
        ids = []
        for column in columns:
            mid = f"github.{name}.{slug(column)}"
            self.publish(mid, counts.get(column, 0), label=column)
            ids.append(mid)
        self.publish_group(f"github.{name}", str(title or name), ids)
