"""The Shutterstock CSV handed to the Vector Studio browser extension through the shared inbox."""
import json
import os

import tagger_core as core


def test_ticket_names_the_csv_and_the_uploaded_files(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "config_dir", lambda: str(tmp_path / "IPTC Tagger"))
    csv = tmp_path / "shutterstock_2026-12-18_17-10.csv"
    csv.write_text("Filename,Description\nIMG_1.jpg,A dog\n", encoding="utf-8")
    t = core.queue_csv_for_extension("shutterstock", str(csv), [str(tmp_path / "IMG_1.jpg"), "IMG_1.jpg", "IMG_2.jpg"])
    assert os.path.dirname(t) == str(tmp_path / "Stock CSV inbox" / "shutterstock")
    data = json.loads(open(t, encoding="utf-8").read())
    assert data["csv"] == str(csv) and data["files"] == ["IMG_1.jpg", "IMG_2.jpg"] and data["source"] == "IPTC Tagger"
    assert not [n for n in os.listdir(os.path.dirname(t)) if n.endswith(".tmp")]


def test_no_ticket_without_a_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "config_dir", lambda: str(tmp_path / "IPTC Tagger"))
    assert core.queue_csv_for_extension("shutterstock", str(tmp_path / "missing.csv"), ["a.jpg"]) == ""


def test_the_setting_is_on_by_default():
    assert core.DEFAULT_SETTINGS["shutterstock_csv_extension"] is True
