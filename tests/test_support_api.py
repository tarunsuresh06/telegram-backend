from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command

from telegram_backend.migrate import alembic_config
from test_shop_api import BOT, legacy_shop, shop


@pytest.fixture
def support(shop, monkeypatch):
    monkeypatch.setenv("ADMIN_USER_IDS", "99")
    client, repo, historical = shop
    for user in (10, 11, 12):
        assert client.put(f"/v1/support/users/{user}/identity", json={"firstName": "Buyer"}, headers=BOT).status_code == 204
    yield client, repo, historical


def create(client, user=10, category=1):
    return client.post(f"/v1/support/users/{user}/tickets", headers=BOT,
                       json={"message": " Need help ", "categoryId": category}).raise_for_status().json()


def test_workflow_and_ownership(support):
    client, repo, _ = support
    url = "/v1/support"
    assert client.get(f"{url}/inactivity").json() == 3
    assert client.put(f"{url}/inactivity", json={"days": 91}).status_code == 422
    assert client.get(f"{url}/tickets", headers=BOT).status_code == 403
    assert client.get(f"{url}/tickets", headers={**BOT, "X-Telegram-Admin-Id": "42"}).status_code == 403
    assert client.get(f"{url}/tickets", headers={**BOT, "X-Telegram-Admin-Id": "99"}).json() == []
    assert client.get(f"{url}/tickets", headers={"X-Staff-Id": "999"}).status_code == 403
    category = client.post(f"{url}/categories", json={"name": " Refund "}).raise_for_status().json()
    assert client.post(f"{url}/categories", json={"name": "refund"}).status_code == 409
    assert client.put(f"{url}/users/10/draft", headers=BOT, json={"categoryId": category["id"]}).json() == "ready"
    assert client.get(f"{url}/users/10/draft", headers=BOT).json()["categoryName"] == "Refund"
    kind, ticket = create(client, category=category["id"])
    assert kind == "created"
    ticket_id = ticket["id"]
    assert client.post(f"{url}/tickets/{ticket_id}/notification", headers=BOT,
                       json={"chatId": -100, "messageId": 7}).status_code == 204
    assert client.get(f"{url}/notification?chat_id=-100&message_id=7", headers=BOT).json()["id"] == ticket_id
    assert client.get(f"{url}/notification?chat_id=-100&message_id=7").status_code == 403
    assert create(client)[0] == "already_open"
    assert client.get(f"{url}/users/10/draft", headers=BOT).json() is None
    assert client.get(f"{url}/users/10/open").status_code == 403
    assert client.post(f"{url}/users/11/tickets/{ticket_id}/messages", headers=BOT, json={"message": "forged"}).json() is None
    assert client.post(f"{url}/users/10/tickets/{ticket_id}/messages", headers=BOT, json={"message": "follow-up"}).json()["sender"] == "user"
    last_user = client.get(f"{url}/tickets/{ticket_id}").json()["lastUserMessageAt"]
    reply = client.post(f"{url}/tickets/{ticket_id}/reply", json={"message": "Help", "staffLabel": "forged"}).raise_for_status().json()
    assert reply["staffLabel"] == "owner"
    assert client.get(f"{url}/tickets/{ticket_id}").json()["lastUserMessageAt"] == last_user
    assert client.delete(f"{url}/categories/{category['id']}").status_code == 409
    assert client.get(f"{url}/tickets?status=open").json()[0]["user"]["telegramId"] == 10
    assert client.get(f"{url}/tickets/count").json() == 1
    assert client.get(f"{url}/tickets/{ticket_id}/buyer").json()["telegramId"] == 10
    assert client.post(f"{url}/tickets/{ticket_id}/close").json()["status"] == "closed"
    assert client.post(f"{url}/tickets/{ticket_id}/close").json() is None
    assert client.post(f"{url}/tickets/{ticket_id}/reply", json={"message": "late"}).json() is None
    with repo._transaction() as conn:
        jobs = conn.execute("SELECT message_id, notice, state FROM support_delivery_jobs ORDER BY id").fetchall()
        assert jobs[0] == {"message_id": reply["id"], "notice": None, "state": "queued"}
        assert jobs[1]["message_id"] is None and jobs[1]["notice"] and jobs[1]["state"] == "queued"
    assert [m["message"] for m in client.get(f"{url}/tickets/{ticket_id}/messages").json()] == [
        "Need help", "follow-up", "Help",
    ]


def test_claim_leases_retries_and_ack(support):
    client, repo, _ = support
    base = "/v1/support/delivery"
    ticket_id = create(client)[1]["id"]
    reply = client.post(f"/v1/support/tickets/{ticket_id}/reply", json={"message": "reply"}).json()
    assert client.post(f"{base}/claim").status_code == 403

    def claim():
        return client.post(f"{base}/claim", headers=BOT).raise_for_status().json()

    def action(job, command, **body):
        return client.post(f"{base}/{job['id']}/{command}", headers=BOT,
                           json={"leaseToken": job["leaseToken"], **body})

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = list(pool.map(lambda _: claim(), range(2)))
    assert sum(job is not None for job in jobs) == 1
    abandoned = next(job for job in jobs if job is not None)
    with repo._transaction() as conn:
        assert conn.execute("SELECT delivered_at FROM ticket_messages WHERE id = %s", (reply["id"],)).fetchone()["delivered_at"] is None
        conn.execute("UPDATE support_delivery_jobs SET lease_until = now() - interval '1 second'")
    recovered = claim()
    assert recovered["id"] == abandoned["id"] and recovered["leaseToken"] != abandoned["leaseToken"]
    assert action(abandoned, "start").status_code == 409
    assert action(recovered, "start").status_code == 204
    assert action(recovered, "ack").status_code == 204
    assert action(recovered, "ack").status_code == 204
    with repo._transaction() as conn:
        assert conn.execute("SELECT delivered_at FROM ticket_messages WHERE id = %s", (reply["id"],)).fetchone()["delivered_at"]
    client.post(f"/v1/support/tickets/{ticket_id}/reply", json={"message": "stuck"})
    job = claim()
    assert action(job, "start").status_code == 204
    with repo._transaction() as conn:
        conn.execute("UPDATE support_delivery_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (job["id"],))
    assert claim() is None
    client.post(f"/v1/support/tickets/{ticket_id}/close")
    for _ in range(5):
        next_job = claim()
        assert next_job["notice"]
        assert action(next_job, "start").status_code == 204
        assert action(next_job, "fail", outcome="retry", retryAfter=0).status_code == 204
        with repo._transaction() as conn:
            conn.execute("UPDATE support_delivery_jobs SET available_at = now() WHERE id = %s", (next_job["id"],))
    assert claim() is None
    with repo._transaction() as conn:
        rows = conn.execute("SELECT state, attempts FROM support_delivery_jobs ORDER BY id").fetchall()
        assert rows == [{"state": "delivered", "attempts": 2}, {"state": "ambiguous", "attempts": 1},
                        {"state": "failed", "attempts": 5}]


def test_worker_restart_and_reply_atomicity(support):
    from telegram_backend.support import SupportStore

    client, repo, _ = support
    stale = create(client)[1]["id"]
    fresh = create(client, user=11)[1]["id"]
    with repo._transaction() as conn:
        conn.execute("UPDATE tickets SET last_user_message_at = %s WHERE id = %s",
                     ((datetime.now(UTC) - timedelta(days=4)).isoformat(), stale))
        conn.execute("ALTER TABLE support_delivery_jobs ADD CHECK (message_id IS NULL)")
    assert client.post(f"/v1/support/tickets/{fresh}/reply", json={"message": "rollback"}).status_code == 503
    assert len(client.get(f"/v1/support/tickets/{fresh}/messages").json()) == 1
    engine = client.app.state.support.engine
    assert client.get("/v1/support/tickets?status=open").json()[0]["ticket"]["status"] == "open"
    assert SupportStore(engine).maintain() == 1
    assert SupportStore(engine).maintain() == 0
    assert client.get(f"/v1/support/tickets/{stale}").json()["status"] == "closed"
    assert client.get(f"/v1/support/tickets/{fresh}").json()["status"] == "open"
    job = client.post("/v1/support/delivery/claim", headers=BOT).json()
    assert job["ticketId"] == stale and "3 days" in job["notice"]
    lease = {"leaseToken": job["leaseToken"]}
    assert client.post(f"/v1/support/delivery/{job['id']}/start", headers=BOT, json=lease).status_code == 204
    assert client.post(f"/v1/support/delivery/{job['id']}/ack", headers=BOT, json=lease).status_code == 204
    assert client.get(f"/v1/support/tickets/{stale}").json()["pendingNotice"] is None


def test_backfill_pending_on_upgrade(legacy_shop):
    client, repo, _ = legacy_shop
    config = alembic_config(repo.database_url, repo.schema)
    assert client.get("/health/ready").status_code == 503
    client.put("/v1/support/users/10/identity", json={"firstName": "Buyer"}, headers=BOT).raise_for_status()
    ticket_id = create(client)[1]["id"]
    with repo._transaction() as conn:
        conn.execute("""
            INSERT INTO ticket_messages (ticket_id, sender, message, created_at, delivered_at)
            VALUES (%s, 'staff', 'pending', 'fixture', NULL), (%s, 'staff', 'already sent', 'fixture', 'fixture')
        """, (ticket_id, ticket_id))
        conn.execute("UPDATE tickets SET status = 'closed', pending_notice = 'legacy notice' WHERE id = %s", (ticket_id,))
    command.upgrade(config, "0004")
    assert client.get("/health/ready").status_code == 503
    with repo._transaction() as conn:
        jobs = conn.execute("""
            SELECT j.notice, m.message, j.state FROM support_delivery_jobs j
            LEFT JOIN ticket_messages m ON m.id = j.message_id ORDER BY j.id
        """).fetchall()
        assert jobs == [{"notice": None, "message": "pending", "state": "queued"},
                        {"notice": "legacy notice", "message": None, "state": "queued"}]
        assert conn.execute("SELECT pending_notice FROM tickets WHERE id = %s", (ticket_id,)).fetchone()["pending_notice"] == "legacy notice"
    command.upgrade(config, "0005")
    assert client.get("/health/ready").status_code == 200
