from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command

from telegram_backend.migrate import alembic_config
from test_shop_api import BOT, PLAN, legacy_shop, shop

ADMIN = {**BOT, "X-Telegram-Admin-Id": "99"}
OTHER = {**BOT, "X-Telegram-Admin-Id": "100"}
EXPIRY = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
URL = "https://t.me/+approved"


@pytest.fixture
def checkout(shop, monkeypatch):
    client, repo, historical = shop
    monkeypatch.setenv("ADMIN_USER_IDS", "99,100")
    plan = client.post("/v1/plans", json=PLAN).raise_for_status().json()
    upi = client.post("/v1/upi", json={"upiId": "pay@upi", "dailyPaymentLimit": 1,
                                      "isActive": True}).raise_for_status().json()
    with repo._transaction() as conn:
        conn.execute("UPDATE settings SET onboarding_complete = 1, onboarding_step = 'done'")
    for user in (10, 11, 12):
        client.put(f"/v1/support/users/{user}/identity", headers=BOT, json={"firstName": "Buyer"}).raise_for_status()
    return client, repo, plan, upi, historical


def select(client, user, plan):
    return client.post(f"/v1/checkout/{user}/plans/{plan}", headers=BOT).raise_for_status().json()


def submit(client, user=10, file="telegram-file"):
    return client.post(f"/v1/checkout/{user}/screenshot", headers=BOT, json={"fileId": file}).raise_for_status().json()


def approval(client, purchase, action, body=None, headers=ADMIN):
    return client.post(f"/v1/payments/{purchase}/approval/{action}", headers=headers, json=body)


def test_checkout_concurrency_rejection_and_resubmission(checkout):
    client, repo, plan, upi, _ = checkout
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda user: select(client, user, plan["id"]), (10, 10, 11, 12)))
    assert rows[0]["purchase"]["id"] == rows[1]["purchase"]["id"]
    counted = {result["purchase"]["id"] for result in rows if result["account"] is not None}
    assert len(counted) == 1
    assert len({result["purchase"]["id"] for result in rows}) == 3
    winner = next(row for row in rows if row["account"] is not None)["purchase"]
    user, payment = winner["userId"], winner["id"]
    assert client.get(f"/v1/checkout/{user}/plans").status_code == 403
    assert client.put(f"/v1/plans/{plan['id']}", json={**PLAN, "priceInr": 799}).status_code == 200
    assert select(client, user, plan["id"])["plan"]["priceInr"] == 799
    other_plan = client.post("/v1/plans", json={**PLAN, "name": "Second"}).raise_for_status().json()
    select(client, user, other_plan["id"])
    second = submit(client, user, "file-two")["purchase"]
    assert second["planId"] == other_plan["id"]
    select(client, user, plan["id"])
    result = submit(client, user)
    assert result["purchase"]["screenshotFileId"] == "telegram-file"
    assert result["purchase"]["screenshotPath"] is None
    assert result["upiId"] == upi["upiId"]
    assert client.post(f"/v1/payments/{payment}/decision/reject", headers=BOT).status_code == 403
    assert client.post(f"/v1/payments/{payment}/decision/reject", headers={**BOT, "X-Telegram-Admin-Id": "42"}).status_code == 403
    assert client.post(f"/v1/checkout/999/purchases/{payment}/revert", headers=BOT, json={"fileId": "telegram-file"}).json() is False
    mapping = {"chatId": -100, "messageId": 789, "fileId": "telegram-file"}
    assert client.post(f"/v1/checkout/{user}/purchases/{payment}/review-message", headers=BOT, json=mapping).status_code == 204
    assert client.post(f"/v1/checkout/{user}/purchases/{payment}/revert", headers=BOT, json={"fileId": "telegram-file"}).json() is False
    assert client.get(f"/v1/payments/{payment}/review-messages", headers=ADMIN).json() == [[-100, 789]]
    assert client.post(f"/v1/payments/{payment}/decision/reject", headers=ADMIN).json() == "rejected"
    replacement = select(client, user, plan["id"])
    assert replacement["purchase"]["id"] != payment
    assert replacement["account"]["id"] == upi["id"]
    assert submit(client, user, "replacement")["purchase"]["screenshotFileId"] == "replacement"
    rows = client.get("/v1/payments/pending", headers=ADMIN).json()["rows"]
    assert {row["purchase"]["id"] for row in rows} == {second["id"], replacement["purchase"]["id"]}


def test_claim_fencing_and_idempotent_completion(checkout):
    client, repo, plan, _, _ = checkout
    select(client, 10, plan["id"])
    payment = submit(client)["purchase"]["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda headers: approval(client, payment, "claim", headers=headers).json(), (ADMIN, OTHER)))
    assert sorted(result["kind"] for result in results) == ["in_progress", "started"]
    claim, owner = next((row, actor) for row, actor in zip(results, (ADMIN, OTHER)) if row["kind"] == "started")
    token = {"attemptId": claim["attemptId"]}
    wrong = OTHER if owner == ADMIN else ADMIN
    assert approval(client, payment, "start", token, headers=wrong).status_code == 409
    with repo._transaction() as conn:
        conn.execute("UPDATE payment_approval_attempts SET lease_until = now() - interval '1 second'")
    claim = approval(client, payment, "claim", headers=wrong).raise_for_status().json()
    assert claim["kind"] == "started"
    assert approval(client, payment, "start", token, headers=owner).status_code == 409
    token = {"attemptId": claim["attemptId"]}
    assert approval(client, payment, "start", token, headers=wrong).json() is True
    assert approval(client, payment, "start", token, headers=wrong).status_code == 409
    with repo._transaction() as conn:
        conn.execute("UPDATE payment_approval_attempts SET lease_until = now() - interval '1 second'")
    assert approval(client, payment, "claim").json()["kind"] == "ambiguous"
    assert client.get(f"/v1/payments/{payment}/approval", headers=owner).json() is None
    assert client.get(f"/v1/payments/{payment}/approval", headers=wrong).json()["state"] == "ambiguous"
    assert client.post(f"/v1/payments/{payment}/decision/reject", headers=ADMIN).json() == "in_progress"
    saved = {**token, "inviteLink": URL, "expiresAt": EXPIRY}
    result = approval(client, payment, "complete", saved, headers=wrong).raise_for_status().json()
    assert result["purchase"]["status"] == "approved"
    assert approval(client, payment, "complete", {**saved, "inviteLink": "https://t.me/+different"}, headers=wrong).json() == result
    assert approval(client, payment, "claim").json()["purchase"]["inviteLink"] == URL
    assert client.get("/v1/checkout/11/invites", headers=BOT).json() == []
    assert client.get("/v1/checkout/10/invites", headers=BOT).json()[0]["purchase"]["inviteLink"] == URL


def test_definitive_and_ambiguous_invite_failures(checkout):
    client, repo, plan, _, _ = checkout
    select(client, 10, plan["id"])
    payment = submit(client)["purchase"]["id"]
    for definitive, expected in ((True, "started"), (False, "ambiguous")):
        claim = approval(client, payment, "claim").json()
        token = {"attemptId": claim["attemptId"]}
        assert approval(client, payment, "start", token).json() is True
        assert approval(client, payment, "fail", {**token, "definitive": definitive}).status_code == 204
        with repo._transaction() as conn:
            current = conn.execute("SELECT status FROM purchases WHERE id = %s", (payment,)).fetchone()["status"]
            assert current == ("payment_pending" if definitive else "approving")
        if not definitive:
            assert approval(client, payment, "claim").json()["kind"] == expected


def test_existing_purchase_statuses_survive_upgrade(legacy_shop, monkeypatch):
    client, repo, _ = legacy_shop
    monkeypatch.setenv("ADMIN_USER_IDS", "99")
    migration = alembic_config(repo.database_url, repo.schema)
    command.upgrade(migration, "0004")
    plan = client.post("/v1/plans", json=PLAN).raise_for_status().json()["id"]
    client.put("/v1/support/users/10/identity", headers=BOT, json={}).raise_for_status()
    with repo._transaction() as conn:
        conn.execute("""
            INSERT INTO purchases (user_id, plan_id, status, screenshot_path, created_at, updated_at, invite_link)
            SELECT 10, %s, status, 's3:screenshots/preserved.png', 'legacy-created', 'legacy-updated',
                   CASE WHEN status = 'approved' THEN 'https://t.me/+legacy' END
            FROM unnest(ARRAY['payment_pending','rejected','approving','approved']) status
        """, (plan,))
        prior = conn.execute("SELECT * FROM purchases ORDER BY id").fetchall()
    command.upgrade(migration, "0005")
    assert client.get("/health/ready").status_code == 200
    assert client.get("/v1/ready", headers=BOT).json() == {"status": "ok", "apiVersion": 1, "service": "bot"}
    assert client.get("/v1/ready", headers={"Authorization": "Bearer invalid"}).status_code == 401
    with repo._transaction() as conn:
        assert conn.execute("SELECT * FROM purchases ORDER BY id").fetchall() == prior
    assert approval(client, prior[2]["id"], "claim").json()["kind"] == "ambiguous"
    assert approval(client, prior[3]["id"], "claim").json()["purchase"]["inviteLink"] == "https://t.me/+legacy"
