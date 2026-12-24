"""ใน รพ. ต้อง login ด้วยชื่อ/รหัส HOSxP ก่อนดูแดชบอร์ด IPD — นอก รพ. เห็นหน้าสาธารณะตามเดิม"""
import hashlib
import re

import pytest

import app as app_mod
import db
import hosxp_gate

HPW = "hos1234"
LAN = {"REMOTE_ADDR": "192.168.1.20"}
OUT = {"REMOTE_ADDR": "127.0.0.1"}
OUT_H = {"X-Forwarded-For": "1.1.1.1"}


def _md5(s):
    return hashlib.md5(s.encode("tis-620")).hexdigest()


@pytest.fixture
def hx(fake_db, monkeypatch):
    accounts = {"nurse1": (_md5(HPW), "N"), "ADMIN": (_md5(HPW), "N"), "old": (_md5(HPW), "Y")}
    calls = []

    def fetch_one(sql, args=None):
        calls.append(args)
        k = next((k for k in accounts if k.lower() == args[0].lower()), None)
        return {"u": k, "h": accounts[k][0], "d": accounts[k][1]} if k else {}
    monkeypatch.setattr(db, "fetch_one", fetch_one)
    gate = app_mod.app.extensions["hosxp_gate"]
    monkeypatch.setitem(gate, "enabled", True)
    monkeypatch.setitem(gate, "ready", True)
    monkeypatch.setattr(app_mod.app, "secret_key", "test-secret")
    monkeypatch.setattr(app_mod, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(hosxp_gate, "_fails", {})
    app_mod.app.config["TESTING"] = True
    return accounts, calls


def _login(c, user, pw, nxt="/"):
    html = c.get("/login?next=" + nxt, environ_base=LAN).get_data(as_text=True)
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    return c.post("/login", data={"csrf": tok, "username": user, "password": pw, "next": nxt}, environ_base=LAN)


@pytest.mark.parametrize("url", ["/", "/?ward=all", "/export.png"])
def test_lan_needs_login(hx, url):
    r = app_mod.app.test_client().get(url, environ_base=LAN)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_api_needs_login(hx):
    assert app_mod.app.test_client().get("/api/data.json", environ_base=LAN).status_code == 401


def test_outside_still_sees_public_view_without_login(hx):
    r = app_mod.app.test_client().get("/", environ_base=OUT, headers=OUT_H)
    assert r.status_code == 200 and hx[1] == []


def test_login_opens_dashboard_and_logout(hx):
    c = app_mod.app.test_client()
    assert _login(c, "nurse1", HPW).status_code == 302
    page = c.get("/", environ_base=LAN)
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "nurse1" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    c.post("/logout", data={"csrf": tok}, environ_base=LAN)
    assert c.get("/", environ_base=LAN).status_code == 302


@pytest.mark.parametrize("user, pw", [("nurse1", "wrong"), ("old", HPW), ("nobody", HPW)])
def test_refused(hx, user, pw):
    c = app_mod.app.test_client()
    assert _login(c, user, pw).status_code == 200
    assert c.get("/", environ_base=LAN).status_code == 302


def test_render_token_lets_local_chromium_in(hx):
    c = app_mod.app.test_client()
    with app_mod.app.test_request_context():
        tok = app_mod._render_token()
    assert c.get("/?print=1&rt=" + tok, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 200


@pytest.mark.parametrize("env, headers, tok", [
    ({"REMOTE_ADDR": "127.0.0.1"}, {}, "bad"),
    ({"REMOTE_ADDR": "127.0.0.1"}, {}, "1.abc"),                            # หมดอายุ
    ({"REMOTE_ADDR": "127.0.0.1"}, {"X-Forwarded-For": "192.168.1.20"}, None),  # มาทาง Apache
    ({"REMOTE_ADDR": "192.168.1.20"}, {}, None),                              # ไม่ใช่เครื่องตัวเอง
])
def test_render_token_rejected(hx, env, headers, tok):
    if tok is None:
        with app_mod.app.test_request_context():
            tok = app_mod._render_token()
    r = app_mod.app.test_client().get("/?rt=" + tok, environ_base=env, headers=headers)
    assert r.status_code == 302


def test_no_secret_key_closes_lan_view(hx, monkeypatch):
    monkeypatch.setitem(app_mod.app.extensions["hosxp_gate"], "ready", False)
    assert app_mod.app.test_client().get("/", environ_base=LAN).status_code == 503


def test_throttle(hx):
    c = app_mod.app.test_client()
    for _ in range(hosxp_gate.MAX_FAILS):
        _login(c, "nurse1", "wrong")
    assert _login(c, "nurse1", HPW).status_code == 429


@pytest.mark.parametrize("nxt", ["//evil.example/x", "https://evil.example/", "/\evil"])
def test_next_is_local_only(hx, nxt):
    r = _login(app_mod.app.test_client(), "nurse1", HPW, nxt)
    assert r.status_code == 302 and r.headers["Location"] in ("/", "http://localhost/")


def test_db_bind_for_ssh_mode():
    bs = chr(92)
    assert db._bind("select 1 where a = %s", ("x'y",)) == "select 1 where a = 'x" + bs + "'y'"


def _login_from(c, ip, user, pw):
    env, h = {"REMOTE_ADDR": "127.0.0.1"}, {"X-Forwarded-For": ip}          # ผ่าน Apache บนเครื่องเดียวกัน
    html = c.get("/login", environ_base=env, headers=h).get_data(as_text=True)
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    return c.post("/login", data={"csrf": tok, "username": user, "password": pw}, environ_base=env, headers=h)


def test_fail_limit_is_per_real_ip_not_the_proxy(hx):
    a = app_mod.app.test_client()
    for i in range(hosxp_gate.MAX_FAILS):
        _login_from(a, "192.168.70.1", f"nobody{i}", "x")
    assert _login_from(a, "192.168.70.1", "nurse1", HPW).status_code == 429
    assert _login_from(app_mod.app.test_client(), "192.168.70.2", "nurse1", HPW).status_code == 302


def test_login_events_reach_login_notify(hx, monkeypatch, tmp_path):
    import login_notify
    sent = []
    monkeypatch.setitem(login_notify._cfg, "path", str(tmp_path / "ln.sqlite"))
    monkeypatch.setitem(login_notify._cfg, "known_user", lambda n: n == "nurse1")
    monkeypatch.setitem(login_notify._cfg, "admins", "nurse1")
    monkeypatch.setattr(login_notify, "_send_async", lambda text, s: sent.append(text))
    monkeypatch.setattr(login_notify, "_start_ticker", lambda: None)
    login_notify._set({"enabled": "1", "client_key": "ck", "secret_key": "sk", "fail_n": "3"})
    c = app_mod.app.test_client()
    for _ in range(3):
        _login_from(c, "192.168.70.9", "mypassword99", "x")
    _login_from(c, "192.168.70.8", "nurse1", HPW)
    assert "192.168.70.9" in sent[0] and "mypassword99" not in sent[0] and "my***(12 ตัว)" in sent[0]
    assert "ผู้ดูแลเข้าระบบ" in sent[-1] and "192.168.70.8" in sent[-1]


def test_any_letter_case_logs_in_as_hosxp_name(hx):
    c = app_mod.app.test_client()
    assert _login(c, "NURSE1", HPW).status_code == 302
    with c.session_transaction() as s:
        assert s["hx_user"] == "nurse1"                    # ตัวตนตาม HOSxP ไม่ใช่ตามที่พิมพ์
    c2 = app_mod.app.test_client()
    _login(c2, "admin", HPW)
    with c2.session_transaction() as s:
        assert s["hx_user"] == "ADMIN"                     # ไม่กลายเป็น admin


def test_letter_case_does_not_reset_failure_limit(hx):
    for u in ("nurse1", "Nurse1", "NURSE1", "nURSE1", "nuRSE1"):
        _login(app_mod.app.test_client(), u, "wrong")
    assert _login(app_mod.app.test_client(), "nurse1", HPW).status_code == 429
