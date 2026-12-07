import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine

from telegram_backend.admin_db import Repository
from telegram_backend.main import app
from telegram_backend.migrate import MIGRATIONS_DIR, alembic_config


@pytest.fixture(params=["current", "historical"])
def shop(request, monkeypatch, tmp_path):
    yield from shop_at(request, monkeypatch, tmp_path, "head")


@pytest.fixture(params=["current", "historical"])
def legacy_shop(request, monkeypatch, tmp_path):
    yield from shop_at(request, monkeypatch, tmp_path, "0003")


def shop_at(request, monkeypatch, tmp_path, target):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database.")
    historical_revision = os.environ.get("TEST_HISTORICAL_REVISION")
    if request.param == "historical" and not historical_revision:
        pytest.skip("Set TEST_HISTORICAL_REVISION to the original 0003_archive.py.")
    schema = f"t{uuid4().hex}"
    repo = Repository(url, schema=schema)
    config = alembic_config(url, schema)
    if request.param == "historical":
        scripts = tmp_path / "migrations"
        shutil.copytree(MIGRATIONS_DIR, scripts, ignore=shutil.ignore_patterns("0003_archive_compat.py", "__pycache__"))
        shutil.copyfile(Path(historical_revision), scripts / "versions" / "0003_archive.py")
        config.set_main_option("script_location", str(scripts))

    def isolated_engine(db_url, **kwargs):
        options = kwargs["connect_args"]["options"]
        kwargs["connect_args"]["options"] = options.replace("search_path=public", f"search_path={schema}")
        return create_engine(db_url, **kwargs)

    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("BOT_API_TOKEN", "b" * 40)
    monkeypatch.setenv("PANEL_API_TOKEN", "p" * 40)
    monkeypatch.setattr("telegram_backend.main.create_engine", isolated_engine)
    monkeypatch.setattr("telegram_backend.main.check_storage", lambda: None)
    try:
        command.upgrade(config, target)
        with TestClient(app, headers={"Authorization": f"Bearer {'p' * 40}"}) as client:
            staff = client.post("/v1/staff/bootstrap", json={"username": "owner", "password": "test-password"})
            client.headers["X-Staff-Id"] = str(staff.json()["id"])
            assert client.get("/health/ready").status_code == (200 if target == "head" else 503)
            yield client, repo, request.param == "historical"
    finally:
        with repo._transaction() as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


BOT = {"Authorization": f"Bearer {'b' * 40}"}
PLAN = dict(name="Starter", description="Access", priceInr=499, groupChatId=-1001,
            groupTitle="Starter group", isActive=True, sortOrder=1)


def test_shop_config_and_messages(shop):
    client, repo, historical = shop
    with repo._transaction() as conn:
        conn.execute("UPDATE settings SET upi_id = 'pay@upi', upi_qr_path = 's3:qr/synthetic', ticket_auto_close_days = 7")
    assert client.patch("/v1/shop/messages", json={"unknown": "x"}).status_code == 422
    assert client.patch("/v1/shop/messages", json={"welcome": "x" * 3501}).status_code == 422
    assert client.patch("/v1/shop/messages", json={"welcome": "x"}, headers=BOT).status_code == 403
    assert client.patch("/v1/shop/messages", json={"welcome": "x"}, headers={"X-Staff-Id": "999"}).status_code == 403
    assert client.patch("/v1/shop/config", json={"step": "done"}).status_code == 422
    assert client.patch("/v1/shop/config", json={"step": "review"}).status_code == 204
    assert client.get("/v1/shop/config").json()["onboardingStep"] == "review"
    assert client.post("/v1/shop/config/open").json() == "messages"
    bodies = {"welcome": " Hello \n", "short_info": "Pick a plan", "approved": "Join {link}", "rejected": "Retry {plan}"}
    assert client.patch("/v1/shop/messages", json=bodies).status_code == 204
    assert client.patch("/v1/shop/messages", json={"short_info": "New info"}).status_code == 204
    assert client.get("/v1/shop/messages", headers=BOT).json() == {**bodies, "short_info": "New info"}
    assert client.post("/v1/shop/config/open").json() == "upi"
    with repo._transaction() as conn:
        conn.execute("INSERT INTO upi_accounts (upi_id, created_at, updated_at) VALUES ('pay@upi', 'test', 'test')")
    assert client.post("/v1/shop/config/open").json() == "plan"
    assert client.post("/v1/plans", json={**PLAN, "groupChatId": -1000000000000}).status_code == 201
    assert client.post("/v1/shop/config/open").json() == "plan"
    assert client.post("/v1/plans", json={**PLAN, "name": "Usable"}).status_code == 201
    assert client.post("/v1/shop/config/open").json() is None
    config = client.get("/v1/shop/config", headers=BOT).json()
    assert config == client.get("/v1/shop/config").json() == {
        "welcomeMessage": " Hello \n", "shortInfo": "New info", "upiId": "pay@upi",
        "upiQrPath": "s3:qr/synthetic", "onboardingComplete": True, "onboardingStep": "done",
    }
    with repo._transaction() as conn:
        assert conn.execute("SELECT ticket_auto_close_days FROM settings").fetchone()["ticket_auto_close_days"] == 7
        if historical:
            assert conn.execute("SELECT archive_since FROM settings").fetchone()["archive_since"] is None


def test_catalog_and_group_deletion(shop):
    client, repo, historical = shop
    assert client.post("/v1/plans", json=PLAN, headers=BOT).status_code == 403
    assert client.post("/v1/plans", json=PLAN, headers={"X-Staff-Id": ""}).status_code == 422
    assert client.post("/v1/plans", json=PLAN, headers={"X-Staff-Id": "999"}).status_code == 403
    for bad in ({"priceInr": -1}, {"priceInr": 1.5}, {"groupChatId": 0}, {"name": "  "}, {"sortOrder": 100001}):
        assert client.post("/v1/plans", json={**PLAN, **bad}).status_code == 422
    added = client.post("/v1/plans", json=PLAN)
    assert added.status_code == 201
    first = added.json()
    plan_path = f"/v1/plans/{first['id']}"
    assert client.get(plan_path).json() == first
    assert client.post("/v1/plans", json={**PLAN, "groupChatId": -2002}).status_code == 409
    assert client.get("/v1/groups/by-chat-id/-2002").json() is None
    other = client.post("/v1/plans", json={**PLAN, "name": "Other", "sortOrder": -1, "isActive": False}).json()
    changed = client.put(plan_path, json={**PLAN, "priceInr": 0})
    assert changed.status_code == 200
    assert client.get("/v1/plans", headers=BOT).json() == client.get("/v1/plans").json() == [other, changed.json()]

    group = client.get("/v1/groups/by-chat-id/-1001").json()
    group_path = f"/v1/groups/{group['id']}"
    membership = "/v1/groups/by-chat-id/-1001/membership"
    assert client.put(membership, json={"status": "administrator"}).status_code == 403
    assert client.put(membership, json={"status": "administrator"}, headers=BOT).status_code == 204
    assert client.put(membership, json={"status": "member", "keepRank": True}, headers=BOT).status_code == 204
    assert client.put(membership, json={"status": "unknown"}, headers=BOT).status_code == 422
    assert client.patch(group_path, json={"title": "Renamed"}).status_code == 204
    invite = "/v1/groups/by-chat-id/-1001/invite"
    assert client.put(invite, json={"url": "https://t.me/+test", "expiresAt": "2027-01-01T00:00:00+00:00"},
                      headers=BOT).status_code == 204
    [group] = client.get("/v1/groups?joined=true").json()
    assert (group["botStatus"], group["title"], group["lastInviteLink"]) == ("administrator", "Renamed", "https://t.me/+test")
    assert client.delete(group_path).status_code == 409
    assert client.put(membership, json={"status": "left"}, headers=BOT).status_code == 204
    assert client.get("/v1/groups?joined=true").json() == []
    assert client.delete(group_path).status_code == 409
    assert client.delete(plan_path).json() == "Starter"
    assert client.get("/v1/groups/by-chat-id/-1001").json() is not None

    if historical:
        with repo._transaction() as conn:
            conn.execute("INSERT INTO archive_sources (group_id) VALUES (%s)", (group["id"],))
        assert client.delete(f"/v1/plans/{other['id']}").status_code == 409
        assert client.get(f"/v1/plans/{other['id']}").json() == other
        with repo._transaction() as conn:
            conn.execute("DELETE FROM archive_sources WHERE group_id = %s", (group["id"],))
    assert client.delete(f"/v1/plans/{other['id']}").json() == "Other"
    assert client.get("/v1/groups/by-chat-id/-1001").json() is None

    joined = client.post("/v1/plans", json={**PLAN, "groupChatId": -2002, "name": "Joined"}).json()
    assert client.put("/v1/groups/by-chat-id/-2002/membership",
                      json={"status": "member"}, headers=BOT).status_code == 204
    assert client.delete(f"/v1/plans/{joined['id']}").json() == "Joined"
    assert client.get("/v1/groups/by-chat-id/-2002").json()["botStatus"] == "member"

    spare = client.post("/v1/groups", json={"chatId": -3003, "title": "Spare"}).json()
    spare_path = f"/v1/groups/{spare['id']}"
    if historical:
        with repo._transaction() as conn:
            conn.execute("INSERT INTO archive_sources (group_id) VALUES (%s)", (spare["id"],))
        assert client.delete(spare_path).status_code == 409
        with repo._transaction() as conn:
            conn.execute("DELETE FROM archive_sources WHERE group_id = %s", (spare["id"],))
    assert client.delete(spare_path).status_code == 204
    assert client.delete(spare_path).status_code == 404

    paid = client.post("/v1/plans", json=PLAN).json()
    with repo._transaction() as conn:
        conn.execute("INSERT INTO users (telegram_id, created_at, updated_at) VALUES (10, 'test', 'test')")
        conn.execute("INSERT INTO purchases (user_id, plan_id, status, created_at, updated_at) "
                     "VALUES (10, %s, 'cancelled', 'test', 'test')", (paid["id"],))
    assert "has a payment" in client.delete(f"/v1/plans/{paid['id']}").json()["detail"]


def test_upi_and_media(shop, monkeypatch, tmp_path):
    client, repo, _ = shop
    png = b"\x89PNG\r\n\x1a\nsynthetic"
    uploaded = {}

    def store(folder, data, suffix):
        ref = f"s3:{folder}/{len(uploaded)}{suffix}"
        uploaded[ref] = data
        return ref

    monkeypatch.setattr("telegram_backend.main.store_image", store)
    monkeypatch.setattr("telegram_backend.media.store_image", store)
    monkeypatch.setenv("FILES_ROOT", str(tmp_path))
    headers = {"Content-Type": "image/png"}
    assert client.post("/v1/media/qr", content=png, headers={**headers, **BOT}).status_code == 403
    assert client.post("/v1/media/qr", content=png, headers={**headers, "X-Staff-Id": "999"}).status_code == 403
    assert client.post("/v1/media/qr", content=b"invalid", headers=headers).status_code == 415
    assert client.post("/v1/media/qr", content=png + bytes(5 * 1024 * 1024), headers=headers).status_code == 413

    qr = client.post("/v1/media/qr", content=png, headers=headers).raise_for_status().json()
    values = {"upiId": " first@upi ", "dailyPaymentLimit": 2, "isActive": True, "qrPath": qr}
    first = client.post("/v1/upi", json=values).raise_for_status().json()
    second = client.post("/v1/upi", json={**values, "upiId": "second@upi"}).raise_for_status().json()
    assert [first["sortOrder"], second["sortOrder"]] == [1, 2]
    assert client.get("/v1/shop/config").json()["upiId"] == "first@upi"
    endpoint = f"/v1/upi/{first['id']}"
    assert client.put(endpoint, json={"upiId": "first@upi", "dailyPaymentLimit": 2, "isActive": False}).json()["qrPath"] == qr
    assert client.delete(f"{endpoint}/qr").status_code == 204
    assert client.delete(endpoint).status_code == 200
    assert client.get("/v1/shop/config").json()["upiQrPath"] == qr
    assert uploaded[qr] == png
    assert client.post("/v1/upi", json={**values, "dailyPaymentLimit": 0}).status_code == 422
    assert client.delete(f"/v1/upi/{second['id']}").status_code == 200
    assert client.get("/v1/shop/config").json()["upiQrPath"] is None

    proofs = [client.post("/v1/media/proofs", content=png, headers=headers).raise_for_status().json()
              for _ in range(5)]
    assert client.post("/v1/media/proofs", content=png, headers=headers).status_code == 409
    assert client.patch(f"/v1/proofs/{proofs[0]['id']}?direction=1").status_code == 204
    assert client.get("/v1/proofs", headers=BOT).json()[0] == proofs[1] | {"sortOrder": 0}
    assert client.delete(f"/v1/proofs/{proofs[1]['id']}").status_code == 204
    assert client.delete(f"/v1/proofs/{proofs[1]['id']}").status_code == 404
    assert [p["sortOrder"] for p in client.get("/v1/proofs").json()] == list(range(4))

    directory = tmp_path / "data" / "qr"
    directory.mkdir(parents=True)
    (directory / "legacy.png").write_bytes(png)
    (tmp_path / "outside.png").write_bytes(png)
    with repo._transaction() as conn:
        conn.execute("UPDATE settings SET upi_qr_path = 'data/qr/legacy.png'")
        conn.execute("""
            INSERT INTO upi_accounts (upi_id, qr_path, created_at, updated_at)
            VALUES ('blocked', 'data/qr/../../outside.png', 'fixture', 'fixture')
        """)
    get_qr = lambda ref: client.get("/v1/media/qr", params={"reference": ref}, headers=BOT)
    assert get_qr("data/qr/legacy.png").content == png
    assert get_qr("data/qr/../../outside.png").status_code == 404
    assert get_qr(qr).status_code == 404
    assert client.get("/v1/media/screenshots", headers=BOT, params={"reference": "anything"}).status_code == 403
