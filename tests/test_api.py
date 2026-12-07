from fastapi.testclient import TestClient

from telegram_backend.main import app


def test_service_credentials(monkeypatch):
    bot_token = "b" * 40
    panel_token = "p" * 40
    monkeypatch.setenv("BOT_API_TOKEN", bot_token)
    monkeypatch.setenv("PANEL_API_TOKEN", panel_token)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused@127.0.0.1/unused")
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/v1/shop/config").status_code == 401
        assert client.get("/v1/plans", headers={"Authorization": "Bearer invalid"}).status_code == 401
        assert client.get("/v1/openapi.json").status_code == 401
        for token in (bot_token, panel_token):
            contract = client.get("/v1/openapi.json", headers={"Authorization": f"Bearer {token}"})
            assert contract.status_code == 200
            assert contract.json()["paths"]["/v1/plans"]["get"]["security"] == [{"HTTPBearer": []}]
        for path in ("/v1/groups", "/v1/groups/by-chat-id/-1001", "/v1/staff/1"):
            assert client.get(path, headers={"Authorization": f"Bearer {bot_token}"}).status_code == 403

def test_staff_lifecycle(monkeypatch, repository):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import create_engine

    legacy_hash = (
        "pbkdf2_sha256$200000$00112233445566778899aabbccddeeff"
        "$fbedad32e7838146932286e8e865b3c3fbbc916b6c6910c819eef6585160c504"
    )
    token = "p" * 40
    panel = {"Authorization": f"Bearer {token}"}
    bot = {"Authorization": f"Bearer {'b' * 40}"}
    monkeypatch.setenv("PANEL_API_TOKEN", token)
    monkeypatch.setenv("BOT_API_TOKEN", "b" * 40)
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])

    def isolated_engine(url, **kwargs):
        options = kwargs["connect_args"]["options"]
        kwargs["connect_args"]["options"] = options.replace("search_path=public", f"search_path={repository.schema}")
        return create_engine(url, **kwargs)

    monkeypatch.setattr("telegram_backend.main.create_engine", isolated_engine)

    def credentials(username, password="example-password"):
        return {"username": username, "password": password}

    def actor(staff_id):
        return {**panel, "X-Staff-Id": str(staff_id)}

    def race(operation, values):
        barrier = Barrier(2)

        def synchronized(value):
            barrier.wait(timeout=5)
            return operation(value)

        with ThreadPoolExecutor(max_workers=2) as threads:
            return list(threads.map(synchronized, values))

    with TestClient(app, headers=panel) as client:
        for method, path in [
            ("GET", "/count"), ("GET", "/1"), ("GET", ""), ("POST", ""),
            ("POST", "/login"), ("POST", "/bootstrap"), ("POST", "/password"), ("DELETE", "/1"),
        ]:
            assert client.request(method, f"/v1/staff{path}", headers=bot).status_code == 403
        assert client.get("/v1/staff/count", headers={"Authorization": ""}).status_code == 401

        assert client.get("/v1/staff/count").json() == 0
        outcomes = race(lambda name: client.post("/v1/staff/bootstrap", json=credentials(name)), ("one", "two"))
        assert sorted(response.status_code for response in outcomes) == [201, 409]
        first = next(response.json() for response in outcomes if response.status_code == 201)
        assert set(first) == {"id", "username", "createdAt"}
        assert client.get("/v1/staff/count").json() == 1
        assert client.delete(f"/v1/staff/{first['id']}", headers=actor(first["id"])).status_code == 409

        with repository._transaction() as conn:
            row = conn.execute(
                "INSERT INTO staff (username, password_hash, created_at, updated_at) "
                "VALUES ('Legacy', %s, 'test', 'test') RETURNING id",
                (legacy_hash,),
            ).fetchone()
        legacy = row["id"]
        login = client.post("/v1/staff/login", json=credentials(" legacy ", "correct-horse ✓"))
        assert login.json() == {"id": legacy, "username": "Legacy", "createdAt": "test"}
        for name, password in [("Legacy", "wrong"), ("missing", "correct-horse ✓")]:
            assert client.post("/v1/staff/login", json=credentials(name, password)).json() is None

        assert client.get("/v1/staff").status_code == 422
        assert client.get("/v1/staff", headers=actor(999)).status_code == 403
        assert client.post("/v1/staff", headers=actor(999), json=credentials("extra")).status_code == 403
        assert client.post("/v1/staff", headers=actor(legacy), json=credentials("legacy")).status_code == 409
        added = client.post("/v1/staff", headers=actor(legacy), json=credentials("editor"))
        assert added.status_code == 201
        editor = added.json()["id"]
        assert set(added.json()) == {"id", "username", "createdAt"}
        assert {row["id"] for row in client.get("/v1/staff", headers=actor(legacy)).json()} == {
            first["id"], legacy, editor,
        }
        for current, new, expected in [
            ("wrong", "new-password", False),
            ("correct-horse ✓", None, True),
            ("correct-horse ✓", "new-password", True),
        ]:
            changed = client.post("/v1/staff/password", headers=actor(legacy), json={
                "currentPassword": current, "newPassword": new,
            })
            assert changed.json() is expected
        assert client.post("/v1/staff/login", json=credentials("Legacy", "correct-horse ✓")).json() is None
        assert client.post("/v1/staff/login", json=credentials("Legacy", "new-password")).json()["id"] == legacy

        assert client.delete("/v1/staff/999", headers=actor(legacy)).status_code == 404
        assert client.delete(f"/v1/staff/{editor}", headers=actor(legacy)).status_code == 204
        assert client.get(f"/v1/staff/{editor}").json() is None
        outcomes = race(
            lambda pair: client.delete(f"/v1/staff/{pair[1]}", headers=actor(pair[0])),
            ((first["id"], legacy), (legacy, first["id"])),
        )
        assert sorted(response.status_code for response in outcomes) == [204, 403]
        assert client.get("/v1/staff/count").json() == 1
