"""Each source against recorded API replies served from a local fake server."""

import json
from pathlib import Path

import pytest
from aiohttp import web

from conftest import fixture

# ---- GitHub -----------------------------------------------------------------------------------


async def test_github(fake_api, make_hub):
    async def notifications(request):
        if request.query.get("page") == "2":
            return web.json_response(fixture("github_notifications_p2.json"))
        nxt = f"{fake_api.url}/notifications?per_page=50&page=2"
        return web.json_response(fixture("github_notifications_p1.json"), headers={"Link": f'<{nxt}>; rel="next"'})

    async def graphql(request):
        body = await request.json()
        assert "user(login" in body["query"] and body["variables"]["number"] == 3
        return web.json_response(fixture("github_project_p2.json" if body["variables"]["cursor"] else "github_project_p1.json"))

    fake_api.add("GET", "/notifications", notifications)
    fake_api.add("GET", "/repos/someone/kublet-apps/actions/runs", "github_runs.json")
    fake_api.add("GET", "/repos/someone/tools/actions/runs", "github_runs_empty.json")
    fake_api.add("POST", "/graphql", graphql)

    hub = await make_hub(
        {"sources": {"github": {
            "api_url": fake_api.url,
            "repos": ["someone/kublet-apps", "someone/tools"],
            "projects": [{"name": "Board", "owner": "someone", "number": 3}],
        }}},
        env={"GITHUB_TOKEN": "test-token"},
    )
    src = hub.sources["github"]
    await src.poll_once()
    assert src.state.status == "ok", src.state.message

    s = hub.store
    assert s.metric_doc("github.notifications")["value"] == 3
    notif = s.list_doc("github.notifications")
    assert notif["items"][0] == {"text": "kublet-apps: Add tiles screen", "status": "warn"}
    assert len(notif["items"]) == 3

    assert s.metric_doc("github.failed_runs") == {"label": "Failed runs", "value": 2, "unit": "",
                                                  "status": "alert", "history": [2]}
    assert s.metric_doc("github.kublet-apps.failed")["value"] == 2
    assert s.metric_doc("github.tools.failed")["status"] == "ok"
    runs = s.list_doc("github.failed_runs")
    assert runs["items"][0] == {"text": "kublet-apps: CI (main)", "status": "alert"} and runs["more"] == 0

    tiles = s.tiles_doc("github.board")
    assert tiles == {"title": "Kublet board", "tiles": [
        {"label": "Todo", "value": 2, "unit": "", "status": "ok"},
        {"label": "In Progress", "value": 1, "unit": "", "status": "ok"},
        {"label": "Review", "value": 0, "unit": "", "status": "ok"},  # the only Review item is a PR
        {"label": "Done", "value": 3, "unit": "", "status": "ok"},
    ]}

    runs_call = fake_api.calls("/repos/someone/kublet-apps/actions/runs")[0]
    assert runs_call.query["status"] == "failure" and runs_call.query["created"].startswith(">=")
    assert runs_call.headers["Authorization"] == "Bearer test-token"


async def test_github_without_token_is_not_configured(make_hub):
    hub = await make_hub({"sources": {"github": {}}})
    await hub.sources["github"].poll_once()
    assert hub.sources["github"].state.status == "not configured"
    assert "GITHUB_TOKEN" in hub.sources["github"].state.message


async def test_github_api_error_is_reported(fake_api, make_hub):
    fake_api.add("GET", "/notifications", 401)
    hub = await make_hub({"sources": {"github": {"api_url": fake_api.url}}}, env={"GITHUB_TOKEN": "x"})
    await hub.sources["github"].poll_once()
    st = hub.sources["github"].state
    assert st.status == "error" and "401" in st.message


# ---- UniFi ------------------------------------------------------------------------------------

def unifi_routes(api):
    root = "/proxy/network/integration/v1/sites"
    site = "88f7af54-98f8-306a-a1c7-c9349722b1f6"
    api.add("GET", root, "unifi_sites.json")
    api.add("GET", f"{root}/{site}/clients", "unifi_clients.json")
    api.add("GET", f"{root}/{site}/devices", "unifi_devices.json")
    classic = "/proxy/network/api/s/default"
    api.add("GET", f"{classic}/stat/alarm", "unifi_alarm.json")
    api.add("GET", f"{classic}/stat/device-basic", "unifi_device_basic.json")
    api.add("POST", f"{classic}/stat/ips/event", "unifi_ips.json")


async def test_unifi_with_api_key(fake_api, make_hub):
    unifi_routes(fake_api)
    fake_api.add("GET", "/proxy/network/api/s/default/stat/health", "unifi_health.json")
    hub = await make_hub({"sources": {"unifi": {"url": fake_api.url}}}, env={"UNIFI_API_KEY": "test-key"})
    src = hub.sources["unifi"]
    await src.poll_once()
    await src.close()
    assert src.state.status == "ok", src.state.message

    s = hub.store
    assert s.metric_doc("unifi.clients")["value"] == 5
    assert s.metric_doc("unifi.clients.wifi")["value"] == 3
    assert s.metric_doc("unifi.clients.wired")["value"] == 1
    assert s.metric_doc("unifi.devices")["value"] == 3
    off = s.metric_doc("unifi.devices.offline")
    assert off["value"] == 1 and off["status"] == "alert"
    assert s.list_doc("unifi.devices")["items"][0] == {"text": "AP Garden: offline", "status": "alert"}
    assert s.metric_doc("unifi.wan.down") == {"label": "Down", "value": 50, "unit": "Mbit/s",
                                              "status": "ok", "history": [50]}
    assert s.metric_doc("unifi.wan.up")["value"] == 10
    assert s.metric_doc("unifi.wan.latency")["value"] == 9
    assert s.metric_doc("unifi.wan")["text"] == "ok"
    assert s.metric_doc("unifi.alarms")["value"] == 1  # archived alarm dropped
    ips = s.list_doc("unifi.ips")
    assert ips["items"][1]["status"] == "alert" and "Log4j" in ips["items"][1]["text"]

    calls = fake_api.calls("/proxy/network/api/s/default/stat/health")
    assert calls[0].headers["X-API-KEY"] == "test-key"
    body = json.loads(fake_api.calls("/proxy/network/api/s/default/stat/ips/event")[0].body)
    assert body["end"] - body["start"] == 24 * 3600 * 1000


async def test_unifi_falls_back_to_login(fake_api, make_hub):
    unifi_routes(fake_api)

    async def health(request):
        if request.headers.get("X-CSRF-Token") != "csrf-1" or "TOKEN" not in request.cookies:
            return web.json_response({"meta": {"rc": "error", "msg": "api.err.LoginRequired"}}, status=401)
        return web.json_response(fixture("unifi_health.json"))

    async def login(request):
        body = await request.json()
        assert body["username"] == "hub" and body["password"] == "pw"
        resp = web.json_response({"unique_id": "u1"}, headers={"X-CSRF-Token": "csrf-1"})
        resp.set_cookie("TOKEN", "jwt")
        return resp

    fake_api.add("GET", "/proxy/network/api/s/default/stat/health", health)
    fake_api.add("POST", "/api/auth/login", login)
    hub = await make_hub({"sources": {"unifi": {"url": fake_api.url}}},
                         env={"UNIFI_API_KEY": "k", "UNIFI_USERNAME": "hub", "UNIFI_PASSWORD": "pw"})
    src = hub.sources["unifi"]
    await src.poll_once()
    await src.close()
    assert src.state.status == "ok", src.state.message
    assert hub.store.metric_doc("unifi.wan.down")["value"] == 50
    assert len(fake_api.calls("/api/auth/login")) == 1


async def test_unifi_login_only_counts_clients_from_health(fake_api, make_hub):
    unifi_routes(fake_api)
    fake_api.add("GET", "/proxy/network/api/s/default/stat/health", "unifi_health.json")
    hub = await make_hub({"sources": {"unifi": {"url": fake_api.url}}},
                         env={"UNIFI_USERNAME": "hub", "UNIFI_PASSWORD": "pw"})
    src = hub.sources["unifi"]
    await src.poll_once()
    await src.close()
    assert hub.store.metric_doc("unifi.clients")["value"] == 20
    assert not fake_api.calls("/proxy/network/integration/v1/sites")
    # devices from the classic API: 3 devices, the one with state 0 is offline
    assert hub.store.metric_doc("unifi.devices")["value"] == 3
    assert hub.store.metric_doc("unifi.devices.offline")["value"] == 1
    assert hub.store.metric_doc("unifi.devices.offline")["status"] == "alert"


async def test_unifi_network11_reads_alarms_and_threats_from_system_log(fake_api, make_hub):
    classic = "/proxy/network/api/s/default"
    fake_api.add("GET", f"{classic}/stat/health", "unifi_health.json")
    fake_api.add("GET", f"{classic}/stat/device-basic", "unifi_device_basic.json")
    fake_api.add("GET", f"{classic}/stat/alarm", 404)  # gone in Network 11
    fake_api.add("POST", f"{classic}/stat/ips/event", 404)
    log = "/proxy/network/v2/api/site/default/system-log"
    fake_api.add("POST", f"{log}/critical", [{"title_raw": "Gateway restarted", "category": "SYSTEM"}])
    fake_api.add("POST", f"{log}/all", {"data": [
        {"category": "SECURITY", "severity": "VERY_HIGH", "title_raw": "Threat Detected and Blocked"},
        {"category": "SECURITY", "severity": "HIGH", "title_raw": "Threat Detected and Blocked"},
        {"category": "CLIENT_DEVICES", "severity": "LOW", "title_raw": "Client connected"},
    ], "total_element_count": 3})
    hub = await make_hub({"sources": {"unifi": {"url": fake_api.url}}},
                         env={"UNIFI_USERNAME": "hub", "UNIFI_PASSWORD": "pw"})
    src = hub.sources["unifi"]
    await src.poll_once()
    await src.close()
    assert src.state.status == "ok", src.state.message
    s = hub.store
    assert s.metric_doc("unifi.alarms")["value"] == 1
    assert s.list_doc("unifi.alarms")["items"] == [{"text": "Gateway restarted", "status": "warn"}]
    assert s.metric_doc("unifi.ips")["value"] == 2 and s.metric_doc("unifi.ips")["status"] == "warn"
    assert s.list_doc("unifi.ips")["items"][0]["status"] == "alert"  # VERY_HIGH
    body = json.loads(fake_api.calls(f"{log}/all")[0].body)
    assert body["pageSize"] == 500 and body["timestampTo"] - body["timestampFrom"] == 24 * 3600 * 1000


# ---- Synology ---------------------------------------------------------------------------------


async def test_synology(fake_api, make_hub):
    calls = {"n": 0}

    async def entry(request):
        q = request.query
        if request.method == "POST":
            form = await request.post()
            assert form["api"] == "SYNO.API.Auth" and form["account"] == "kublet" and form["passwd"] == "pw"
            assert form["session"] == "webui"  # non-admins may only sign in to an app's session
            return web.json_response(fixture("synology_login.json"))
        assert q["_sid"] == "FAKE-SID-1"
        calls["n"] += 1
        if calls["n"] == 1:  # first call: session expired -> re-login and retry
            return web.json_response(fixture("synology_session_expired.json"))
        name = {"SYNO.Core.System": "synology_storage.json",
                "SYNO.Core.System.Utilization": "synology_utilization.json",
                "SYNO.Core.DSMNotify": "synology_notify.json"}[q["api"]]
        return web.json_response(fixture(name))

    fake_api.add("GET", "/webapi/entry.cgi", entry)
    fake_api.add("POST", "/webapi/entry.cgi", entry)
    hub = await make_hub({"sources": {"synology": {"url": fake_api.url}},
                          "metrics": {"synology.*.free_pct": {"warn": 25, "alert": 10, "below": True}}},
                         env={"SYNOLOGY_USERNAME": "kublet", "SYNOLOGY_PASSWORD": "pw"})
    src = hub.sources["synology"]
    await src.poll_once()
    await src.close()
    assert src.state.status == "ok", src.state.message

    s = hub.store
    free = s.metric_doc("synology.volume1.free_pct")
    assert free["value"] == 20 and free["unit"] == "%" and free["status"] == "warn"
    assert s.metric_doc("synology.volume1.free_tb")["value"] == pytest.approx(1.53, abs=0.01)
    assert s.metric_doc("synology.volume2.health")["text"] == "degraded"
    assert s.metric_doc("synology.volume2.health")["status"] == "alert"
    assert s.metric_doc("synology.cpu")["value"] == 12
    assert s.metric_doc("synology.ram")["value"] == 42
    disks = s.metric_doc("synology.disks")
    assert disks["value"] == 1 and disks["text"] == "1 bad" and disks["status"] == "alert"
    health = s.list_doc("synology.health")
    assert health["items"][0] == {"text": "volume2: degraded", "status": "alert"}
    assert {"text": "Drive 2: normal, SMART warning", "status": "warn"} in health["items"]
    assert s.metric_doc("synology.notifications")["value"] == 2
    assert s.list_doc("synology.notifications")["items"][0] == {"text": "Drive 2 SMART status is warning", "status": "warn"}
    assert [t["label"] for t in s.tiles_doc("synology")["tiles"]] == ["volume1 free", "CPU", "RAM", "Disks"]
    assert len(fake_api.calls("/webapi/entry.cgi")) == 6  # 2 logins + expired + 3 APIs


# ---- Gmail ------------------------------------------------------------------------------------


class FakeIMAP:
    instances: list["FakeIMAP"] = []

    def __init__(self, host, port):
        self.host, self.port, self.log = host, port, []
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.log.append(("login", user, password))
        return "OK", [b"kublet@gmail.com authenticated (Success)"]

    def status(self, folder, items):
        self.log.append(("status", folder, items))
        return "OK", [b'"INBOX" (UNSEEN 7)']  # recorded imap.gmail.com reply

    def logout(self):
        self.log.append(("logout",))


async def test_gmail(make_hub):
    hub = await make_hub({"sources": {"gmail": {}}},
                         env={"GMAIL_ADDRESS": "kublet@gmail.com", "GMAIL_APP_PASSWORD": "app-pw"})
    src = hub.sources["gmail"]
    src.imap_factory = FakeIMAP
    await src.poll_once()
    assert src.state.status == "ok", src.state.message
    assert hub.store.metric_doc("gmail.unread")["value"] == 7
    imap = FakeIMAP.instances[-1]
    assert (imap.host, imap.port) == ("imap.gmail.com", 993)
    assert imap.log == [("login", "kublet@gmail.com", "app-pw"), ("status", "INBOX", "(UNSEEN)"), ("logout",)]


# ---- Outlook ----------------------------------------------------------------------------------


class FakeMsal:
    def __init__(self, client_id, authority, cache, signed_in=True):
        self.client_id, self.authority, self.cache = client_id, authority, cache
        self.signed_in = signed_in
        self.flows = []

    def get_accounts(self):
        return [{"username": "someone@outlook.com"}] if self.signed_in else []

    def acquire_token_silent(self, scopes, account):
        self.cache.has_state_changed = True
        return {"access_token": "graph-token"} if self.signed_in else None

    def initiate_device_flow(self, scopes):
        self.flows.append(scopes)
        return {"user_code": "ABCD1234", "verification_uri": "https://microsoft.com/devicelogin",
                "message": "To sign in, use a web browser...", "expires_in": 900}

    def acquire_token_by_device_flow(self, flow):
        self.signed_in = True
        return {"access_token": "graph-token"}


async def test_outlook(fake_api, make_hub, tmp_path):
    async def inbox(request):
        assert request.headers["Authorization"] == "Bearer graph-token"
        return web.json_response(fixture("graph_inbox.json"))

    fake_api.add("GET", "/v1.0/me/mailFolders/inbox", inbox)
    hub = await make_hub({"sources": {"outlook": {"graph_url": f"{fake_api.url}/v1.0"}}},
                         env={"OUTLOOK_CLIENT_ID": "00000000-0000-0000-0000-000000000000"})
    src = hub.sources["outlook"]
    made = []
    src.app_factory = lambda cid, auth, cache: made.append(FakeMsal(cid, auth, cache)) or made[-1]
    await src.poll_once()
    assert src.state.status == "ok", src.state.message
    assert hub.store.metric_doc("outlook.unread")["value"] == 12
    assert made[0].authority == "https://login.microsoftonline.com/consumers"
    assert Path(tmp_path, "outlook_token_cache.json").exists()


async def test_outlook_device_login(fake_api, make_hub, aiohttp_client):
    import asyncio

    from kublet_hub.web import make_app

    fake_api.add("GET", "/v1.0/me/mailFolders/inbox", "graph_inbox.json")
    hub = await make_hub({"sources": {"outlook": {"graph_url": f"{fake_api.url}/v1.0"}}},
                         env={"OUTLOOK_CLIENT_ID": "cid"})
    src = hub.sources["outlook"]
    src.app_factory = lambda cid, auth, cache: FakeMsal(cid, auth, cache, signed_in=False)
    await src.poll_once()
    assert src.state.status == "login needed"

    c = await aiohttp_client(make_app(hub, autostart=False))
    r = await (await c.post("/api/outlook/login", json={}, headers={"X-Kublet-Admin": "1"})).json()
    assert "user_code" in r, r
    assert r["user_code"] == "ABCD1234" and r["verification_uri"].startswith("https://")
    for _ in range(100):  # background thread finishes the flow and triggers a poll
        if hub.store.metric_doc("outlook.unread"):
            break
        await asyncio.sleep(0.02)
    assert hub.store.metric_doc("outlook.unread")["value"] == 12
    assert src.login["state"] == "ok" and src.state.status == "ok"
