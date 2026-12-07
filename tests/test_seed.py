import json

import pytest

from telegram_backend.seed import ContentError, apply_content, load_content, main, parse_content


def _payload(plans):
    return {
        "welcome_message": "Welcome.",
        "short_info": "Pay with UPI.",
        "upi_id": "shop@upi",
        "upi_qr_path": "",
        "proofs": [],
        "plans": plans,
    }


def test_parser_rejects_more_than_five_proofs():
    payload = _payload([])
    payload["proofs"] = [f"{index}.png" for index in range(6)]
    with pytest.raises(ContentError, match="5 proof"):
        parse_content(payload, root=None)


def test_parser_rejects_a_missing_proof_file(tmp_path):
    payload = _payload([])
    payload["proofs"] = ["missing.png"]
    with pytest.raises(ContentError, match="File not found"):
        parse_content(payload, tmp_path)


def test_parser_rejects_bad_plans():
    with pytest.raises(ContentError, match="unique"):
        parse_content(
            _payload(
                [
                    {"name": "Starter", "price_inr": 1, "group_chat_id": -1},
                    {"name": "Starter", "price_inr": 2, "group_chat_id": -2},
                ]
            ),
            root=None,
        )
    with pytest.raises(ContentError, match="price_inr"):
        parse_content(_payload([{"name": "Starter", "price_inr": "499", "group_chat_id": -1}]), root=None)
    with pytest.raises(ContentError, match="group_chat_id"):
        parse_content(_payload([{"name": "Starter", "price_inr": 499}]), root=None)


def test_replace_updates_price_and_hides_removed_plans(repository, tmp_path):
    first = parse_content(
        _payload([
            {"name": "Starter", "description": "A", "price_inr": 499, "group_chat_id": -1001, "sort_order": 1},
            {"name": "Pro", "description": "B", "price_inr": 999, "group_chat_id": -1002, "sort_order": 2},
        ]),
        tmp_path,
    )
    apply_content(repository, first, replace=False)
    second = parse_content(
        _payload([
            {"name": "Starter", "description": "A2", "price_inr": 700, "group_chat_id": -1001, "sort_order": 1},
        ]),
        tmp_path,
    )

    with pytest.raises(ContentError, match="--replace"):
        apply_content(repository, second, replace=False)
    apply_content(repository, second, replace=True)

    with repository._transaction() as conn:
        starter, pro = conn.execute(
            "SELECT price_inr, description, is_active FROM plans ORDER BY id"
        ).fetchall()
        assert starter["price_inr"] == 700
        assert starter["description"] == "A2"
        assert pro["is_active"] == 0
        assert conn.execute("SELECT upi_id FROM settings").fetchone()["upi_id"] == "shop@upi"


def test_cli_loads_a_content_file(repository, tmp_path):
    qr = tmp_path / "qr.png"
    qr.write_bytes(b"png")
    proof = tmp_path / "proof.png"
    proof.write_bytes(b"png")
    payload = _payload(
        [{"name": "Starter", "description": "Access", "price_inr": 499, "group_chat_id": -100123, "sort_order": 1}]
    )
    payload["upi_qr_path"] = str(qr)
    payload["proofs"] = [str(proof)]
    content_path = tmp_path / "content.json"
    content_path.write_text(json.dumps(payload), encoding="utf-8")
    main(
        [
            "--file",
            str(content_path),
            "--db",
            repository.database_url,
            "--schema",
            repository.schema,
        ]
    )
    assert repository.count_plans() == 1
    with repository._transaction() as conn:
        assert conn.execute("SELECT onboarding_complete FROM settings").fetchone()["onboarding_complete"] == 1
        assert conn.execute("SELECT file_path FROM proof_images").fetchone()["file_path"] == str(proof)
    loaded = load_content(content_path, tmp_path)
    assert loaded.upi_qr_path == str(qr)

def test_seed_uploads_media_and_resets_incomplete_onboarding(repository, tmp_path, monkeypatch):
    from unittest.mock import Mock

    from telegram_backend import media_store

    client = Mock()
    monkeypatch.setenv("S3_ENDPOINT", "http://unused")
    monkeypatch.setattr(media_store, "_storage", lambda: (client, "seed-bucket"))
    proof = tmp_path / "proof.png"
    proof.write_bytes(b"synthetic png")
    payload = _payload([])
    payload["proofs"] = [proof.name]
    repository.complete_onboarding()

    apply_content(repository, parse_content(payload, tmp_path), replace=False, root=tmp_path)

    client.put_object.assert_called_once()
    upload = client.put_object.call_args.kwargs
    assert upload["Bucket"] == "seed-bucket"
    assert upload["Body"] == b"synthetic png"
    assert upload["ContentType"] == "image/png"
    assert upload["Key"].startswith("proofs/")
    with repository._transaction() as conn:
        state = conn.execute("SELECT onboarding_complete, onboarding_step FROM settings").fetchone()
        assert state == {"onboarding_complete": 0, "onboarding_step": "messages"}
        assert conn.execute("SELECT file_path FROM proof_images").fetchone()["file_path"] == f"s3:{upload['Key']}"
