"""12/28 の事前のお知らせ: LINE の一時的な失敗のときだけ、同じ再送キーで送り直す（2通届けない・止まらなくならない）。"""

import io
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

import tests.test_enroll as E  # noqa: E402
from app import db  # noqa: E402
from app.services import discord, enroll, notify  # noqa: E402
from tests.test_enroll import START, clock, jst, register, signup, st  # noqa: E402,F401

T0 = jst(2026, 12, 28, 10)
REAL_PUSH = notify.push_user


class Line:
    """LINE の push。受け付けたキーを覚え、2回目は 409（届けない）。mode の順に失敗する。"""

    def __init__(self):
        self.modes, self.default, self.tries, self.arrived, self.keys = [], None, [], [], set()

    def __call__(self, req, timeout=None):
        body, key = json.loads(req.data), req.headers.get("X-line-retry-key")
        self.tries.append((body["to"], key))
        mode = self.modes.pop(0) if self.modes else self.default
        err = lambda c: urllib.error.HTTPError(req.full_url, c, "x", {}, None)  # noqa: E731
        if mode == "monthly":
            raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO(b'{"message":"You have reached your monthly limit."}'))
        if isinstance(mode, int):
            raise err(mode)
        if mode == "down":
            raise urllib.error.URLError("down")
        if key and key in self.keys:
            raise err(409)
        self.keys.add(key)
        self.arrived.append((body["to"], body["messages"][0]["text"]))
        if mode == "lost":  # 届いたのに、応答だけ来ない
            raise TimeoutError("timed out")
        if mode == "crash":  # 届いた直後にアプリが落ちた
            raise KeyboardInterrupt
        return type("R", (), {"status": 200, "__enter__": lambda s: s, "__exit__": lambda s, *a: False})()


@pytest.fixture
def line(st, clock, monkeypatch):  # noqa: F811
    db.upsert_channel(1, name="①", kind="notify", access_token="tok", capacity=9999)
    people = [signup(), signup()]
    for c, ch in zip(people, ("standard", "ticket")):
        register(c, st, ch, clock)
        db.update_user(c.uid, line_channel_no=1, notify=1)
    fake = Line()
    fake.a, fake.b, fake.alerts = people[0], people[1], []
    monkeypatch.setattr(notify, "push_user", REAL_PUSH)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(discord, "send", lambda ch, text, *a, **k: fake.alerts.append(text) if ch == "alerts" else None)
    yield fake
    with db.connect() as con:
        con.execute("DELETE FROM line_channels")


def run(clock, until, step=60):  # noqa: F811
    while clock.t <= until:
        enroll.send_notices()
        clock.t += step


@pytest.mark.parametrize("mode", ["down", 500, 503, 429])
def test_temporary_failure_is_sent_again(line, clock, mode):  # noqa: F811
    clock.t = T0
    line.modes = [mode] * 4
    run(clock, T0 + 3600)
    assert sorted(to for to, _ in line.arrived) == sorted([line.a.line, line.b.line])
    for to in (line.a.line, line.b.line):  # 送り直しは同じ人に同じキー・人ごとに別のキー
        assert len({k for t, k in line.tries if t == to}) == 1
    assert len({k for _t, k in line.tries}) == 2
    assert all(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", k) for _t, k in line.tries)
    assert not line.alerts and db.line_count(line.a.uid, "2026-12") == 1


def test_success_is_same_as_before(line, clock):  # noqa: F811
    clock.t = T0 - 60
    enroll.send_notices()
    assert not line.tries
    clock.t = T0
    assert enroll.send_notices() == 2 and enroll.send_notices() == 0
    assert db.enrollment(line.a.uid)["noticed_at"] == T0
    assert line.arrived[0][1].startswith(
        "お知らせ: 1月1日にスタンダード（月300円）が始まり、以後は毎月1日に自動で更新します。登録したカードに請求します。\n"
        "やめるときは12月31日までに、アプリの設定「1月1日からの使い方」から取りやめてください。1円も請求しません。"
        "取りやめても12月31日までは無料で使えます。")


@pytest.mark.parametrize("mode", ["lost", "crash"])
def test_unknown_result_never_arrives_twice(line, clock, mode):  # noqa: F811
    """届いたか分からない（時間切れ・送った直後に落ちた）→ 同じキーで確かめ、2通目は届かない。"""
    clock.t = T0
    line.modes = [mode]
    try:
        enroll.send_notices()
    except KeyboardInterrupt:
        pass
    run(clock, T0 + 3600)
    assert sorted(to for to, _ in line.arrived) == sorted([line.a.line, line.b.line])
    assert db.enrollment(line.a.uid)["noticed_at"] and db.enrollment(line.b.uid)["noticed_at"] and not line.alerts


def test_crash_before_sending_is_sent_later(line, clock, monkeypatch):  # noqa: F811
    """印を書いてから送るまでの間に落ちた → 次の回に送る。"""
    clock.t = T0

    def die(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(notify, "push_user", die)
    with pytest.raises(KeyboardInterrupt):
        enroll.send_notices()
    monkeypatch.setattr(notify, "push_user", REAL_PUSH)
    run(clock, T0 + 600)
    assert len(line.arrived) == 2


def test_gives_up_with_one_alert(line, clock):  # noqa: F811
    clock.t = T0
    line.default = "down"
    run(clock, T0 + 30 * 3600, step=300)
    per = len(line.tries) / 2
    assert 5 < per < 40 and len(line.alerts) == 1  # 間を空けて送り直し、12時間であきらめて1回だけ知らせる
    assert f"#{line.a.uid}（" in line.alerts[0] and f"#{line.b.uid}（" in line.alerts[0]
    line.default, n = None, len(line.tries)
    run(clock, T0 + 40 * 3600, step=300)  # LINE が直っても、キーの期限が切れたあとには送らない
    assert len(line.tries) == n and not line.arrived and len(line.alerts) == 1


def test_never_after_start(line, clock):  # noqa: F811
    """12/31 の夜から失敗が続いた → 1/1 0:00 からは送らず、知らせる。"""
    clock.t = START - 600
    line.default = 500
    run(clock, START - 1)
    line.default, n = None, len(line.tries)
    clock.t = START
    db.update_enrollment(line.a.uid, state="started")  # 移行が先に終わっていても知らせる
    run(clock, START + 3600)
    assert len(line.tries) == n and not line.arrived and len(line.alerts) == 1


def test_people_who_get_nothing_end_in_one_round(line, clock):  # noqa: F811
    """通知を切っている人は送らずに終わり（警告なし）。LINE に断られた人は送り直さず、運営に知らせる。"""
    clock.t = T0
    db.update_user(line.a.uid, notify=0)
    line.default = 400
    run(clock, T0 + 3600)
    assert [to for to, _ in line.tries] == [line.b.line] and db.enrollment(line.a.uid)["noticed_at"] == T0
    assert len(line.alerts) == 1 and f"#{line.b.uid}（" in line.alerts[0] and f"#{line.a.uid}（" not in line.alerts[0]


def test_monthly_limit_is_not_retried(line, clock):  # noqa: F811
    """公式 LINE の月の送信数の上限（429）は、送り直しても届かないので、すぐ運営に知らせる。"""
    clock.t = T0
    line.default = "monthly"
    run(clock, T0 + 3600)
    assert len(line.tries) == 2 and len(line.alerts) == 1


def test_changed_choice_uses_another_key(line, clock):  # noqa: F811
    """送り直しの間に選び直した → 新しい内容を別のキーで1通。同じキーで中身の違うものは送らない。"""
    clock.t = T0
    line.default = "down"
    enroll.send_notices()
    assert line.a.post("/api/enroll/change", json={"choice": "premium"}).status_code == 200
    line.default, n = None, len(line.tries)
    run(clock, T0 + 3600)
    first, again = line.tries[0], [t for t in line.tries[n:] if t[0] == line.a.line]
    got = [t for to, t in line.arrived if to == line.a.line and t.startswith("お知らせ")]
    assert first[0] == line.a.line and len(again) == 1 and again[0][1] != first[1]
    assert len(got) == 1 and "プレミアム（月500円）" in got[0]


def test_canceled_while_retrying(line, clock, st):  # noqa: F811
    clock.t = T0
    line.default = "down"
    enroll.send_notices()
    assert line.a.post("/api/enroll/cancel").status_code == 200
    line.default, n = None, len(line.arrived)
    run(clock, T0 + 3600)
    assert not [1 for to, t in line.arrived[n:] if to == line.a.line and t.startswith("お知らせ")]


def test_other_messages_are_unchanged(line, clock):  # noqa: F811
    """ほかの通知は、再送キーなし・失敗は False のまま。"""
    line.modes = ["down", None]
    u = db.get_user(line.a.uid)
    assert notify.push_user("enroll", u, text="x") is False and notify.push_user("enroll", u, text="x") is True
    assert [k for _t, k in line.tries] == [None, None]
