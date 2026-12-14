import json

from app import audit, models


def test_masks_sensitive_fields_in_db_and_stdout(capsys):
    audit.log(
        "auth", "test_event", actor="admin",
        password="supersecret", token="abc123", secret_key="xyz", other="sichtbar",
    )

    entries = models.list_audit()
    assert len(entries) == 1
    detail_raw = entries[0]["detail"]
    detail = json.loads(detail_raw)

    assert detail["password"] != "supersecret"
    assert detail["token"] != "abc123"
    assert detail["secret_key"] != "xyz"
    assert detail["other"] == "sichtbar"
    assert "supersecret" not in detail_raw
    assert "abc123" not in detail_raw
    assert "xyz" not in detail_raw

    captured = capsys.readouterr()
    assert "supersecret" not in captured.out
    assert "abc123" not in captured.out


def test_masks_nested_structures():
    audit.log("targets", "test_event", detail={"nested": {"secret": "geheim"}, "label": "sichtbar"})

    entries = models.list_audit()
    detail = json.loads(entries[0]["detail"])
    assert detail["detail"]["nested"]["secret"] != "geheim"
    assert detail["detail"]["label"] == "sichtbar"


def test_rejects_unknown_category():
    try:
        audit.log("nicht_vorhanden", "event")
        assert False, "hätte ValueError werfen müssen"
    except ValueError:
        pass
