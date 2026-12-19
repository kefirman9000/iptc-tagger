"""Uploading to stock sites, against small FTP/FTPS servers running inside the tests (adapted from StockUp)."""
import csv
import hashlib
import json
import os
import time

import pytest
from PIL import Image

import tagger_core as core
import uploader as up
from ftp_server import FTPTestServer, make_cert
from test_window import qapp, window  # noqa: F401  (the real window, offscreen)


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def wait(cond, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture(autouse=True)
def no_keychain_or_stockup(monkeypatch, tmp_path):
    monkeypatch.setattr(up, "_keyring", lambda: None)               # never touch your real keychain
    monkeypatch.setattr(up, "stockup_dirs", lambda: [str(tmp_path / "StockUp")])


@pytest.fixture
def cert(tmp_path):
    c = make_cert(str(tmp_path))
    if not c:
        pytest.skip("openssl isn't installed, so the encrypted-connection tests can't run")
    return c


@pytest.fixture
def servers(tmp_path):
    made = []

    def make(name, cert=None, **kw):
        root = tmp_path / f"server_{name}"
        root.mkdir()
        s = FTPTestServer(str(root), cert=cert, **kw)
        s.root = str(root)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def photos(folder, n=3, size=(1600, 1200)):
    out = []
    for i in range(n):
        p = os.path.join(folder, f"p{i}.jpg")
        Image.effect_noise(size, 60 + i).convert("RGB").save(p, quality=95)   # big enough to take a moment
        out.append(p)
    return out


def site(server, name, password="pw"):
    s = server.site(name, password=password)
    s["label"] = up.SITES[name]["label"]
    return s


def run(paths, sites, **kw):
    u = up.Uploader(paths, sites, **kw)
    assert u.start()
    wait(lambda: not u.status()["running"])
    return u


def test_uploads_exact_files_plain_and_encrypted(tmp_path, servers, cert):
    ps = photos(str(tmp_path))
    plain, enc = servers("plain"), servers("enc", cert=cert)
    u = run(ps, [site(plain, "shutterstock"), site(enc, "dreamstime")])
    st = u.status()["sites"]
    assert st["shutterstock"]["done"] == st["dreamstime"]["done"] == 3
    assert st["shutterstock"]["encrypted"] is False and st["dreamstime"]["encrypted"] is True
    for s in (plain, enc):
        assert sorted(os.listdir(s.root)) == ["p0.jpg", "p1.jpg", "p2.jpg"]
        assert all(sha(os.path.join(s.root, f)) == sha(os.path.join(str(tmp_path), f)) for f in os.listdir(s.root))
    rows = list(csv.DictReader(open(up.receipt_path(), encoding="utf-8")))
    assert len(rows) == 6 and {r["encrypted"] for r in rows if r["site"] == "Dreamstime"} == {"yes"}


def test_nothing_is_sent_twice(tmp_path, servers):
    ps = photos(str(tmp_path), 2)
    srv = servers("a")
    run(ps, [site(srv, "alamy")])
    assert len(srv.stors) == 2
    u = run(ps, [site(srv, "alamy")])
    assert len(srv.stors) == 2 and u.status()["sites"]["alamy"]["skipped"] == 2       # remembered
    # a photo StockUp already sent counts too
    os.makedirs(up.stockup_dirs()[0], exist_ok=True)                # (a temp folder in tests)
    os.makedirs(tmp_path / "x")
    extra = photos(str(tmp_path / "x"), 1)
    with open(os.path.join(up.stockup_dirs()[0], "upload_history.json"), "w", encoding="utf-8") as fh:
        json.dump({"sha": {sha(extra[0]): {"pond5": {"date": "2026-11-01"}}}}, fh)
    p = up.plan(extra, "pond5")
    assert not p["send"] and p["sent"][0][1] == "before (by StockUp)"


def test_a_file_already_on_the_server_is_not_overwritten(tmp_path, servers):
    ps = photos(str(tmp_path), 1)
    srv = servers("s")
    with open(os.path.join(srv.root, "p0.jpg"), "wb") as fh:
        fh.write(b"someone else's file")
    u = run(ps, [site(srv, "123rf")])
    assert open(os.path.join(srv.root, "p0.jpg"), "rb").read() == b"someone else's file"
    assert "already on the 123RF server" in " ".join(u.status()["sites"]["123rf"]["notes"])


def test_stop_part_way_removes_the_half_sent_photo(tmp_path, servers):
    ps = photos(str(tmp_path), 1, size=(3000, 2400))
    srv = servers("slow", slow=0.05)
    u = up.Uploader(ps, [site(srv, "depositphotos")])
    u.start()
    wait(lambda: u.status()["sites"]["depositphotos"]["bytes"] > 100_000)
    u.stop()
    wait(lambda: not u.status()["running"])
    assert u.status()["sites"]["depositphotos"]["state"] == "stopped"
    assert os.listdir(srv.root) == []                                  # never half a photo on the site


def test_pause_and_resume_sends_a_complete_photo(tmp_path, servers):
    ps = photos(str(tmp_path), 1, size=(3000, 2400))
    srv = servers("slow", slow=0.02)
    u = up.Uploader(ps, [site(srv, "pond5")])
    u.start()
    wait(lambda: u.status()["sites"]["pond5"]["bytes"] > 100_000)
    u.pause(True)
    wait(lambda: u.status()["sites"]["pond5"]["state"] == "paused")
    assert os.listdir(srv.root) == []                                  # the half-sent part was removed
    srv.slow = 0
    u.pause(False)
    wait(lambda: not u.status()["running"])
    assert sha(os.path.join(srv.root, "p0.jpg")) == sha(ps[0])


def test_wrong_password_stops_that_site_only(tmp_path, servers):
    ps = photos(str(tmp_path), 1)
    good, bad = servers("good"), servers("bad")
    u = run(ps, [site(good, "alamy"), site(bad, "shutterstock", password="nope")])
    st = u.status()["sites"]
    assert st["shutterstock"]["state"] == "error" and "Couldn't connect" in st["shutterstock"]["errors"][0]
    assert st["alamy"]["done"] == 1


def test_only_jpegs_go(tmp_path):
    ps = photos(str(tmp_path), 1)
    raw = tmp_path / "p.nef"
    raw.write_bytes(b"raw")
    p = up.plan(ps + [str(raw)], "shutterstock")
    assert p["send"] == ps and p["left_out"][0][0] == str(raw)


def test_safe_names_for_sites_that_mangle_accents():
    assert up.remote_name("shutterstock", "/x/Café Crème #2.jpg") == "Cafe_Creme_2.jpg"
    assert up.remote_name("alamy", "/x/Café Crème #2.jpg") == "Café Crème #2.jpg"


def test_logins_saved_and_shared_with_stockup(tmp_path):
    up.save_login("alamy", "me@example.com", "secret")
    s = {x["name"]: x for x in up.load_sites()}
    assert s["alamy"]["username"] == "me@example.com" and s["alamy"]["password"] == "secret"
    assert s["alamy"]["source"] == "IPTC Tagger"
    if os.name != "nt":
        assert oct(os.stat(up.logins_path()).st_mode & 0o777) == "0o600"      # only you can read it
    # a login saved in StockUp is used when IPTC Tagger has none for that site
    d = up.stockup_dirs()[0]
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "stockup_sites.ini"), "w", encoding="utf-8") as fh:
        fh.write("[shutterstock]\nusername = ssuser\npassword = sspw\nremote_dir = /\n")
    s = {x["name"]: x for x in up.load_sites()}
    assert (s["shutterstock"]["username"], s["shutterstock"]["password"], s["shutterstock"]["source"]) == \
        ("ssuser", "sspw", "StockUp")
    up.save_login("alamy", "", clear=True)
    assert {x["name"]: x for x in up.load_sites()}["alamy"]["username"] == ""


def test_upload_window_end_to_end(window, make_photos, servers, monkeypatch):
    from test_window import add, wait as wait_ui
    app, win = window
    paths = make_photos(2)
    add(win, paths)
    a, b = win.photos
    ss, al = servers("ss"), servers("al")
    sites = []
    for name, srv in (("shutterstock", ss), ("alamy", al)):
        s = site(srv, name)
        s["source"] = "IPTC Tagger"
        sites.append(s)
    for name in [n for n in up.SITE_ORDER if n not in ("shutterstock", "alamy")]:     # the rest: no login
        sites.append({"name": name, "label": up.SITES[name]["label"], "protocol": "ftp", "host": "", "port": 21,
                      "username": "", "password": "", "remote_dir": "/", "source": ""})
    monkeypatch.setattr(up, "load_sites", lambda: [dict(x) for x in sites])
    a.title = "A New Title Not Saved Yet"                       # unsaved: the upload has to wait
    w = win.open_upload([a, b])
    wait_ui(lambda: bool(w.plans), what="plans")
    assert w.rows["shutterstock"]["cb"].isChecked() and "dreamstime" not in w.rows   # only agencies with a login
    assert "more agencies" in w.more.text()
    w._refresh_buttons()
    assert not w.btn_start.isEnabled() and w.warn_box.isVisibleTo(w)
    win.save_photos([a])
    wait_ui(lambda: not a.changed and not a.busy, what="save")
    # these test photos are tiny: each site's size rule leaves them out, unless Send anyway
    assert len(w.plans["alamy"]["refused"]) == 2 and not w.plans["alamy"]["send"]
    w.anyway.setChecked(True)
    wait_ui(lambda: len(w.plans["alamy"]["send"]) == 2, what="plans with Send anyway")
    w._refresh_buttons()
    assert w.btn_start.isEnabled()
    w.start()
    wait_ui(lambda: not w.uploader.status()["running"], what="upload", timeout=60)
    w._tick()
    names = sorted(os.path.basename(p) for p in paths)
    assert sorted(os.listdir(al.root)) == names                              # Alamy: the names as they are
    assert sorted(os.listdir(ss.root)) == sorted(up.safe_name(n) for n in names)   # Shutterstock: no accents
    assert all(sha(os.path.join(al.root, os.path.basename(p))) == sha(p) for p in paths)   # exact, as saved
    assert w.next_steps.isVisibleTo(w) and "Submit page" in w.next_steps.text()
    assert w.btn_ss_csv.isVisibleTo(w)
    made = [f for f in os.listdir(os.path.dirname(paths[0])) if f.startswith("shutterstock_") and f.endswith(".csv")]
    assert len(made) == 1 and made[0] in w.next_steps.text()                 # the Shutterstock CSV, made by itself
    inbox = core.csv_inbox_dir("shutterstock")                               # ...and handed to the browser extension
    tickets = [json.load(open(os.path.join(inbox, n), encoding="utf-8")) for n in os.listdir(inbox) if n.endswith(".json")]
    assert len(tickets) == 1 and os.path.basename(tickets[0]["csv"]) == made[0]
    assert sorted(tickets[0]["files"]) == sorted(os.path.basename(p) for p in paths)
    assert "extension" in w.next_steps.text()
    w.close()


def test_agencies_that_show_their_server_and_your_own(tmp_path, servers):
    srv = servers("fp")
    up.save_login("freepik", "me", "pw", host="127.0.0.1", port=srv.port, protocol="ftp")
    up.save_login("other1", "u", "pw", host="127.0.0.1", port=srv.port, protocol="ftp", label="Mostphotos")
    s = {x["name"]: x for x in up.load_sites()}
    assert (s["freepik"]["host"], s["freepik"]["port"]) == ("127.0.0.1", srv.port)
    assert s["other1"]["label"] == "Mostphotos"
    assert s["vecteezy"]["protocol"] == "sftp" and s["vecteezy"]["host"] == ""     # nothing saved yet
    ps = photos(str(tmp_path), 1)
    u = run(ps, [dict(s["other1"], username="u", password="pw")])
    assert u.status()["sites"]["other1"]["label"] == "Mostphotos" and os.listdir(srv.root) == ["p0.jpg"]
    rows = list(csv.DictReader(open(up.receipt_path(), encoding="utf-8")))
    assert rows[-1]["site"] == "Mostphotos"
    assert "no server yet" in up.test_login(dict(s["vecteezy"], username="x", password="y"))


def test_a_csv_for_each_site_with_categories(tmp_path):
    import site_files as sf
    rows = [{"file": "a.jpg", "folder": "", "title": "Protein Shakes on a Store Shelf for Health-Conscious Consumers",
             "description": "", "keywords": ["protein shake", "nutrition", "fitness", "grocery store"],
             "editorial": True, "categories": [], "adobe_category": None, "city": "Tokyo", "region": "",
             "country": "Japan", "bare_title": "Protein Shakes on a Store Shelf for Health-Conscious Consumers"},
            {"file": "b.jpg", "folder": "", "title": "Paint Cans on a Store Shelf", "description": "",
             "keywords": ["paint", "hardware store", "diy"], "editorial": False, "categories": [],
             "adobe_category": None}]
    files = sf.write_site_csvs(str(tmp_path), rows, [k for k, _, _ in sf.SITE_CSVS], day="2026-11-09")
    assert sorted(os.path.basename(f) for f in files) == sorted(
        ["shutterstock_2026-11-09.csv", "adobe_2026-11-09.csv", "dreamstime_2026-11-09.csv",
         "depositphotos_2026-11-09.csv", "123rf_2026-11-09.csv", "pond5_2026-11-09.csv",
         "metadata_2026-11-09.csv"])
    read = lambda n: list(csv.DictReader(open(os.path.join(str(tmp_path), n + "_2026-11-09.csv"), encoding="utf-8-sig")))
    ss, ad, dt = read("shutterstock"), read("adobe"), read("dreamstime")
    assert ss[0]["Categories"] == "Food and drink,Objects" and ss[1]["Categories"] == "Objects,Industrial"
    assert ad[0]["Category"] == "4" and ad[1]["Category"] == "10"            # Drinks, Industry
    assert dt[0]["Category 1"] == "185" and dt[0]["Editorial"] == "1"       # Editorial -> Commercial first
    assert read("pond5")[0]["city"] == "Tokyo" and read("pond5")[0]["country"] == "Japan"
    assert read("123rf")[0]["country"] == "Japan"
    assert ad[0]["Title"] == "Protein Shakes on a Store Shelf for Health-Conscious Consumers"
    # the same minute again: a second set, nothing replaced
    again = sf.write_site_csvs(str(tmp_path), rows, ["adobe"], day="2026-11-09")
    assert os.path.basename(again[0]) == "adobe_2026-11-09 (2).csv"
    # the AI's own choice is used first
    c = sf.pick_categories("Protein Shakes on a Shelf", "", ["protein"], False, ["Food and drink"], 7)
    assert c["shutterstock"][0] == "Food and drink" and c["adobe"] == 7


def test_export_csv_dialog_makes_one_per_ticked_site(window, make_photos, monkeypatch, tmp_path):
    import upload_window as uw
    from test_window import add
    app, win = window
    add(win, make_photos(2))
    for ph in win.photos:
        ph.title, ph.keywords = "Christmas Lights Display on a Store Shelf", ["christmas", "lights", "holiday"]
    out = tmp_path / "csvs"

    def fake_exec(self):
        for k, cb in self.boxes.items():
            cb.setChecked(k in ("shutterstock", "dreamstime"))
        self.where.setText(str(out))
        self._accept()
        return True
    monkeypatch.setattr(uw.SiteCsvDialog, "exec", fake_exec)
    win.export_csv()
    names = sorted(os.listdir(out))
    assert len(names) == 2 and names[0].startswith("dreamstime_") and names[1].startswith("shutterstock_")
    assert win.settings["csv_sites"] == ["shutterstock", "dreamstime"]
    line = win.review._categories_line(win.photos[0])
    assert "Shutterstock: Holidays" in line and "Dreamstime: Christmas" in line


def test_csv_names_have_the_time_and_what_is_left_to_do():
    import re
    import site_files as sf
    import tagger_core as core
    assert re.fullmatch(r"shutterstock_\d{4}-\d\d-\d\d_\d\d-\d\d\.csv", core.csv_file_name("shutterstock"))
    # Adobe: plain, no commas, no dateline, 70 characters at most, cut at a word
    t = core.adobe_title("Tokyo, Japan - November 9, 2026: Protein Shakes, Bars and Powders on a Supermarket Shelf "
                         "for Health-Conscious Shoppers", "Protein Shakes, Bars and Powders on a Supermarket Shelf for "
                         "Health-Conscious Shoppers")
    assert "," not in t and "Tokyo" not in t and len(t) <= 70 and t.startswith("Protein Shakes Bars")
    assert not t.endswith(" ")
    assert core.parse_location("Austin, TX") == {"city": "Austin", "state": "TX", "country": "United States"}
    assert core.parse_location("Tokyo, Japan")["country"] == "Japan"
    assert core.parse_location("Tbilisi, Georgia")["country"] == "Georgia"
    rows = [{"file": "a.jpg", "title": "Woman Shopping for Groceries", "keywords": ["woman", "shopping"]},
            {"file": "b.jpg", "title": "Dog in a Park", "keywords": ["dog"]},
            {"file": "c.jpg", "title": "Store Shelf", "keywords": ["shelf"], "editorial": True, "country": "Japan"},
            {"file": "d.jpg", "title": "Crowd at a Parade", "keywords": ["crowd"], "editorial": True}]
    assert [sf.release_reason(r) for r in rows] == ["people", "property", "", ""]   # editorial needs none
    w = " | ".join(sf.csv_warnings(rows, ["adobe", "pond5"]))
    assert "Model release: 1 photo" in w and "a.jpg" in w and "Property release" in w
    assert "Adobe Stock: 2 editorial photos" in w and "Illustrative Editorial" in w
    assert "Country: 3 photos" in w
    assert "Adobe Stock:" not in " ".join(sf.csv_warnings(rows, ["shutterstock"]))


def test_istock_folder_and_results(window, make_photos, monkeypatch, tmp_path):
    from test_window import add, wait as wait_ui
    app, win = window
    paths = make_photos(2, size=(2400, 1600))                     # 3.8 MP: big enough for iStock
    add(win, paths)
    monkeypatch.setattr(up, "load_sites", lambda: [])
    w = win.open_upload(list(win.photos), check=False)
    wait_ui(lambda: bool(w.plans) or not w.rows, what="plans")
    w.prepare_istock()
    wait_ui(lambda: getattr(w, "istock_folder", ""), what="iStock folder")
    made = sorted(os.listdir(os.path.join(w.istock_folder, "Creative")))
    assert made == sorted(os.path.basename(p) for p in paths)
    assert all(sha(os.path.join(w.istock_folder, "Creative", os.path.basename(p))) == sha(p) for p in paths)
    from upload_window import ResultsDialog
    rep = tmp_path / "shutterstock_report.csv"
    rep.write_text("Filename,Status,Reason\na.jpg,Approved,\nb.jpg,Rejected,Focus\n", encoding="utf-8")
    d = ResultsDialog(w)
    r = d.import_file(str(rep))
    assert r and r["site"] == "shutterstock" and r["photos"] == 2
    assert "Focus" in d.view.toPlainText()
    d.close()
    w.close()


def test_alamy_uploads_go_into_its_stock_folder():
    import ftplib
    assert up._remote_dir("alamy", "") == "Stock" and up._remote_dir("alamy", "/") == "Stock"
    assert up._remote_dir("alamy", "Archive stock") == "Archive stock"            # your own choice stays
    assert up._remote_dir("shutterstock", "/") == "/"

    class FakeFtp:
        def __init__(self, folders):
            self.folders, self.at = folders, "/"

        def cwd(self, d):
            if d not in self.folders:
                raise ftplib.error_perm("550 No such folder")
            self.at = d

        def nlst(self):
            return list(self.folders)

    conn = up.FTPConn.__new__(up.FTPConn)
    conn.ftp = FakeFtp(["Live News", "stock", "Vectors"])
    conn._cd({"remote_dir": "Stock", "host": "upload.alamy.com"})
    assert conn.ftp.at == "stock"                                                  # found whatever its case
    conn.ftp = FakeFtp(["Vectors"])
    import pytest
    with pytest.raises(RuntimeError, match="no 'Stock' folder"):
        conn._cd({"remote_dir": "Stock", "host": "upload.alamy.com"})


def test_photos_sent_to_alamys_top_level_go_again():
    old = {"alamy": {"abc": {"date": "2026-11-12", "file": "a.jpg"}},
           "shutterstock": {"abc": {"date": "2026-11-12", "file": "a.jpg"}}}
    assert up.sent_before("alamy", "abc", old, {}) == ""                 # went where Alamy doesn't look
    assert up.sent_before("shutterstock", "abc", old, {}) == "2026-11-12"
    new = {"alamy": {"abc": {"date": "2026-11-14", "file": "a.jpg", "dir": "Stock"}}}
    assert up.sent_before("alamy", "abc", new, {}) == "2026-11-14"


def test_which_photos_go_where_rules():
    names = ["shutterstock", "adobe", "alamy"]
    on = lambda d: [n for n, (s, _w) in d.items() if s]
    assert on(up.choose_sites(names)) == names                                    # default: everywhere
    assert on(up.choose_sites(names, editorial=True)) == ["shutterstock", "alamy"]   # editorial: not Adobe
    rules = {"red": ["shutterstock", "adobe"], "green": ["alamy"]}
    assert on(up.choose_sites(names, "red", True, rules)) == ["shutterstock", "adobe"]   # the label's choice wins
    assert on(up.choose_sites(names, "green", False, rules)) == ["alamy"]
    assert on(up.choose_sites(names, "blue", False, rules)) == names                 # a label with no choice
    assert on(up.choose_sites(names, "green", False, rules, {"shutterstock": True})) == ["shutterstock", "alamy"]


def test_each_photo_goes_only_where_it_is_ticked(window, make_photos, servers, monkeypatch):
    from test_window import add, wait as wait_ui
    app, win = window
    paths = make_photos(2)
    add(win, paths)
    a, b = win.photos
    ss, al = servers("ss2"), servers("al2")
    sites = []
    for name, srv in (("shutterstock", ss), ("alamy", al)):
        s = site(srv, name)
        s["source"] = "IPTC Tagger"
        sites.append(s)
    monkeypatch.setattr(up, "load_sites", lambda: [dict(x) for x in sites])
    w = win.open_upload([a, b], check=False)
    wait_ui(lambda: bool(w.plans), what="plans")
    assert w.where.rowCount() == 2 and w.where_sites == ["shutterstock", "alamy"]
    w.anyway.setChecked(True)                                    # (the test photos are tiny)
    wait_ui(lambda: len(w.plans["alamy"]["send"]) == 2, what="plans")
    w.where.item(1, 1).setCheckState(app_qt().Unchecked)         # b: not to Shutterstock
    assert b.upload_sites == {"shutterstock": False} and w.assigned("shutterstock") == {a.path}
    assert "<b>1</b> to send" in w.rows["shutterstock"]["what"].text()
    assert "<b>2</b> to send" in w.rows["alamy"]["what"].text()
    w._toggle_column(2)                                          # Alamy's column: all off
    assert w.assigned("alamy") == set()
    w._toggle_column(2)                                          # and on again
    assert w.assigned("alamy") == {a.path, b.path}
    w.start()
    wait_ui(lambda: not w.uploader.status()["running"], what="upload", timeout=60)
    assert sorted(os.listdir(ss.root)) == [up.safe_name(os.path.basename(a.path))]
    assert sorted(os.listdir(al.root)) == sorted(os.path.basename(p) for p in paths)
    w.close()
    # the choice is kept for next time, and Reset forgets it
    w = win.open_upload([a, b], check=False)
    assert w.where.item(1, 1).checkState() == app_qt().Unchecked
    w._reset_where()
    assert b.upload_sites is None and w.where.item(1, 1).checkState() == app_qt().Checked
    w.close()


def app_qt():
    from PySide6.QtCore import Qt
    return Qt.CheckState


def test_right_click_upload_to(window, make_photos, monkeypatch):
    from test_window import add
    app, win = window
    add(win, make_photos(2))
    a, b = win.photos
    monkeypatch.setattr(win, "upload_site_names", lambda: ["shutterstock", "alamy"])
    win.set_upload_site([a, b], "alamy", False)
    assert a.upload_sites == b.upload_sites == {"alamy": False}
    win.set_upload_site([a], "shutterstock", False)
    assert a.upload_sites == {"alamy": False, "shutterstock": False}
    win.set_upload_site([a, b], None, None)
    assert a.upload_sites is None and b.upload_sites is None


def test_pond5_csv_matches_its_template(window, make_photos, tmp_path):
    """The columns of Pond5's own metadata template, titles within 80 characters, at most 50 keywords."""
    import csv as _csv
    from test_window import add
    import site_files as sf
    app, win = window
    add(win, make_photos(2))
    a, b = win.photos
    a.title = ("Tokyo, Japan - November 9, 2026: Glass Jars of Honey on a Wooden Market Stall Shelf, Local Produce for "
               "Healthy Breakfasts")
    a.keywords = [f"honey{i}" for i in range(60)]
    b.title, b.keywords = "Red Barn in Snow", ["barn", "snow", "winter", "farm", "rural"]
    win.settings["pond5_price"] = 25
    path = win.make_pond5_csv([a, b])
    assert os.path.basename(path).startswith("pond5_") and path.endswith(".csv")
    with open(path, encoding="utf-8") as f:
        rows = list(_csv.reader(f))
    assert rows[0] == ["originalfilename", "title", "description", "keywords", "city", "region", "country",
                       "specifysource", "modelreleased", "propertyreleased", "release", "copyright", "price",
                       "pricelarge", "editorial"]
    ra, rb = rows[1], rows[2]
    assert ra[0] == os.path.basename(a.path) and len(ra[1]) <= 80
    assert len(ra[3].split(",")) == sf.POND5_KEYWORDS_MAX and ra[3].startswith("honey0,honey1")
    assert ra[12] == "25" and rb[1] == "Red Barn in Snow"
    win.settings["pond5_price"] = 0
    path2 = win.make_pond5_csv([b])
    assert path2 != path                                          # never replaces the earlier one
    with open(path2, encoding="utf-8") as f:
        assert list(_csv.reader(f))[1][12] == ""                 # no price: set on Pond5



def test_pond5_csv_limits_from_its_guide(window, make_photos):
    """Pond5's guide: descriptions at most 200 characters, and Let Pond5 set my price (setpriceforme = 1)."""
    import csv as _csv
    from test_window import add
    import site_files as sf
    app, win = window
    add(win, make_photos(1))
    a = win.photos[0]
    a.title, a.keywords = "Honey Jars on a Shelf", [f"k{i}" for i in range(12)]
    a.description = ("Glass jars of golden honey stand in neat rows on a rustic wooden shelf at a farm market. "
                     "Handwritten labels show the flavours, and dried flowers hang beside them in the warm morning "
                     "light, ready for shoppers looking for local produce.")
    win.settings.update(pond5_price_by_pond5=True, pond5_price=25)
    with open(win.make_pond5_csv([a]), encoding="utf-8") as f:
        rows = list(_csv.reader(f))
    assert rows[0][-1] == "setpriceforme" and rows[1][-1] == "1" and rows[1][12] == ""
    assert len(rows[1][2]) <= sf.POND5_DESCRIPTION_MAX and rows[1][2].endswith(".")
    assert rows[1][2].startswith("Glass jars of golden honey stand in neat rows")
