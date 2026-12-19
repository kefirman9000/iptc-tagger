"""The Upload window: send photos to your stock sites with a progress bar for each, and the Logins window.
The uploading itself is in uploader.py (adapted from StockUp)."""
import os
import threading

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

import tagger_core as core
import theme
import upload_prep as prep
import uploader as up

GREY = "#8a8f98"
STATE_WORDS = {"waiting": "Waiting", "connecting": "Connecting…", "uploading": "Uploading", "finishing":
               "Finishing a photo…", "tidying up": "Removing a half-sent photo…", "paused": "Paused",
               "stopped": "Stopped", "error": "Couldn't upload", "finished": "Done",
               "finished with errors": "Done, with problems", "ordering": "Shuffling the order…",
               "making a copy": "Making an adjusted copy…"}
CSV_AFTER = ("adobe", "depositphotos", "123rf", "pond5")   # sites whose CSV you upload on their website


class LoginsDialog(QDialog):
    """Your login for each agency, in three groups. Passwords go in the computer's keychain."""

    def __init__(self, parent, settings: dict):
        super().__init__(parent)
        self.setWindowTitle("Agencies and logins")
        self.setMinimumWidth(900)
        self.settings = settings
        lay = QVBoxLayout(self)
        where = up.keychain_name()
        info = QLabel("Your FTP login for each agency you upload to. Leave the others empty: only agencies with a "
                      "login show in the Upload window. "
                      + (f"Passwords are kept in {where}. " if where else
                         "Passwords are kept in a settings file only you can read. ")
                      + "Logins you saved in StockUp are used here too, until you save one here.")
        info.setWordWrap(True)
        lay.addWidget(info)
        body = QWidget()
        grid = QGridLayout(body)
        grid.setHorizontalSpacing(8)
        self.rows = {}
        logins = {s["name"]: s for s in up.load_sites()}
        r = 0
        for title, names in up.SITE_GROUPS:
            head = QLabel(f"<b>{title}</b>")
            head.setStyleSheet("padding-top:8px")
            grid.addWidget(head, r, 0, 1, 6)
            r += 1
            if any(up.SITES[n].get("needs_host") for n in names):
                for c, h in enumerate(("Agency", "Username", "Password", "Server", "Port / type")):
                    grid.addWidget(QLabel(f"<span style='color:{GREY}'>{h}</span>"), r, c)
                r += 1
            for name in names:
                s, rules = logins[name], up.SITES[name]
                if rules.get("custom"):
                    lbl = QLineEdit(s["label"] if s["label"] != rules["label"] else "")
                    lbl.setPlaceholderText(rules["label"] + ": its name")
                else:
                    lbl = QLabel(s["label"])
                lbl.setToolTip(rules["login_hint"])
                user = QLineEdit(s["username"])
                user.setPlaceholderText("username")
                user.setToolTip(rules["login_hint"])
                pw = QLineEdit()
                pw.setEchoMode(QLineEdit.Password)
                pw.setPlaceholderText(("saved" + (" in StockUp" if s["source"] == "StockUp" else ""))
                                      if s["password"] else "password")
                host = port = proto = None
                if rules.get("needs_host"):
                    host = QLineEdit(s["host"])
                    host.setPlaceholderText("server, from the agency's upload page")
                    host.setToolTip(rules["login_hint"])
                    port = QLineEdit(str(s["port"]))
                    port.setMaximumWidth(56)
                    from PySide6.QtWidgets import QComboBox
                    proto = QComboBox()
                    for key, text in (("ftp", "FTP"), ("ftps", "FTPS"), ("sftp", "SFTP")):
                        proto.addItem(text, key)
                    proto.setCurrentIndex(max(0, proto.findData(s["protocol"])))
                    proto.currentIndexChanged.connect(
                        lambda *_, pr=proto, po=port: po.setText("22" if pr.currentData() == "sftp" else "21"))
                test = QPushButton("Test")
                test.setToolTip("Try this login now (takes up to 15 seconds)")
                result = QLabel()
                result.setWordWrap(True)
                result.setMinimumWidth(150)
                test.clicked.connect(lambda *_, n=name: self._test(n))
                grid.addWidget(lbl, r, 0)
                grid.addWidget(user, r, 1)
                grid.addWidget(pw, r, 2)
                if host is not None:
                    grid.addWidget(host, r, 3)
                    pp = QHBoxLayout()
                    pp.addWidget(port)
                    pp.addWidget(proto)
                    grid.addLayout(pp, r, 4)
                grid.addWidget(test, r, 5)
                grid.addWidget(result, r, 6)
                self.rows[name] = {"label": lbl, "user": user, "pw": pw, "host": host, "port": port,
                                   "proto": proto, "result": result, "site": s}
                r += 1
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(3, 2)
        grid.setColumnStretch(6, 2)
        from PySide6.QtWidgets import QFrame, QScrollArea
        scroll = QScrollArea()
        scroll.setWidget(body)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        lay.addWidget(scroll, 1)
        self.enc_only = QCheckBox("Encrypted connections only (skip an agency that only offers plain FTP)")
        self.enc_only.setChecked(bool(settings.get("upload_encrypted_only", False)))
        lay.addWidget(self.enc_only)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def _site_now(self, name):
        w = self.rows[name]
        site = dict(w["site"], username=w["user"].text().strip())
        if w["pw"].text():
            site["password"] = w["pw"].text()
        if w["host"] is not None:
            site["host"] = w["host"].text().strip()
            try:
                site["port"] = int(w["port"].text())
            except ValueError:
                pass
            site["protocol"] = w["proto"].currentData()
        return site

    def _test(self, name):
        """Try the login in the background (up to 15 seconds) and show the answer when it comes."""
        result = self.rows[name]["result"]
        result.setText("Testing…")
        answer = []
        site, enc = self._site_now(name), self.enc_only.isChecked()
        threading.Thread(target=lambda: answer.append(up.test_login(site, enc)), daemon=True).start()

        def check():
            if not answer:
                QTimer.singleShot(200, check)
                return
            why = answer[0]
            ok, bad = theme.color("ok"), theme.color("bad")
            result.setText(f"<span style='color:{ok}'>Works</span>" if not why else
                           f"<span style='color:{ok}'>Works</span> ({why[6:]})" if why.startswith("works") else
                           f"<span style='color:{bad}'>{why}</span>")
        QTimer.singleShot(200, check)

    def _save(self):
        for name, w in self.rows.items():
            s = w["site"]
            u = w["user"].text().strip()
            extra = {}
            if w["host"] is not None:
                extra = {"host": w["host"].text().strip(), "port": w["port"].text().strip() or None,
                         "protocol": w["proto"].currentData()}
            if isinstance(w["label"], QLineEdit):
                extra["label"] = w["label"].text().strip()
            if not u and s["source"] == "IPTC Tagger":
                up.save_login(name, "", clear=True)
            elif u and (u != s["username"] or w["pw"].text() or s["source"] != "IPTC Tagger" or extra):
                up.save_login(name, u, w["pw"].text() or (s["password"] if s["source"] == "StockUp" else ""),
                              **extra)
        self.settings["upload_encrypted_only"] = self.enc_only.isChecked()
        core.save_settings(self.settings)
        self.accept()


class LabelSitesDialog(QDialog):
    """Which sites each colour label goes to: a tick per label and site."""

    def __init__(self, parent, site_names, rules: dict):
        super().__init__(parent)
        self.setWindowTitle("Sites by colour label")
        self.site_names = site_names
        lay = QVBoxLayout(self)
        intro = QLabel("Choose where photos with each colour label go. A label with <b>Every ticked site</b> on "
                       "(or no label at all) goes everywhere you upload. The ticks you change for a single photo "
                       "under Which photos go where always win.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        g = QGridLayout()
        g.addWidget(QLabel("<b>Label</b>"), 0, 0)
        g.addWidget(QLabel("<b>Every ticked site</b>"), 0, 1)
        for c, n in enumerate(site_names, start=2):
            g.addWidget(QLabel(f"<b>{up.SITES[n]['label']}</b>"), 0, c)
        self.boxes = {}
        for r, (key, name, colour, _k) in enumerate(core.LABELS, start=1):
            g.addWidget(QLabel(f"<span style='color:{colour}'>●</span> {name}"), r, 0)
            every = QCheckBox()
            every.setChecked(key not in rules)
            g.addWidget(every, r, 1)
            ticks = {}
            for c, n in enumerate(site_names, start=2):
                cb = QCheckBox()
                cb.setChecked(n in rules.get(key, site_names))
                cb.setEnabled(key in rules)
                g.addWidget(cb, r, c)
                ticks[n] = cb
            every.toggled.connect(lambda on, ticks=ticks: [cb.setEnabled(not on) for cb in ticks.values()])
            self.boxes[key] = (every, ticks)
        lay.addLayout(g)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def rules(self) -> dict:
        return {key: [n for n, cb in ticks.items() if cb.isChecked()]
                for key, (every, ticks) in self.boxes.items() if not every.isChecked()}


class UploadWindow(QDialog):
    """Pick the sites, see what will be sent, then upload with Pause / Resume / Stop."""

    def __init__(self, win, photos, scope: str):
        super().__init__(win)
        self.win = win
        self.photos = list(photos)
        self.paths = [p.path for p in self.photos]
        self.uploader = None
        self.plans = {}
        self.setWindowTitle("Upload to stock sites")
        self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint
                            | Qt.WindowMinMaxButtonsHint | Qt.WindowSystemMenuHint)
        self.setMinimumWidth(760)
        lay = QVBoxLayout(self)
        n = len(self.photos)
        head = QLabel(f"<b>{n} photo{'s' if n != 1 else ''}</b> ({scope}). Only JPEGs are sent, exactly as they are "
                      "saved: the title, description and keywords go inside them. Nothing already on a site is "
                      "overwritten, and nothing is sent twice.")
        head.setWordWrap(True)
        lay.addWidget(head)
        self.unsaved = QLabel()
        self.unsaved.setWordWrap(True)
        self.unsaved.setStyleSheet(f"background:{theme.color('unsaved_bg')}; color:{theme.color('unsaved_fg')}; "
                                   "padding:6px; border-radius:4px")
        self.btn_save = QPushButton("Save Metadata first")
        self.btn_save.clicked.connect(lambda *_: self.win.save_photos([p for p in self.photos if p.changed]))
        warn = QHBoxLayout()
        warn.addWidget(self.unsaved, 1)
        warn.addWidget(self.btn_save)
        self.warn_box = QWidget()
        self.warn_box.setLayout(warn)
        lay.addWidget(self.warn_box)

        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(12)
        for c, h in enumerate(("Site", "Login", "What will happen", "Progress")):
            self.grid.addWidget(QLabel(f"<b>{h}</b>"), 0, c)
        self.rows = {}
        lay.addLayout(self.grid)

        # which photos go where: a tick for each photo and site (not every photo to every site)
        where_head = QHBoxLayout()
        self.where_title = QLabel("<b>Which photos go where</b>")
        where_head.addWidget(self.where_title)
        hint = QLabel("Untick a box to keep that photo off that site. Click a site's name to tick or untick its "
                      "whole column; right-click a photo for quick choices.")
        hint.setStyleSheet(f"color:{GREY}")
        hint.setWordWrap(True)
        where_head.addWidget(hint, 1)
        self.btn_by_label = QPushButton("By Colour Label…")
        self.btn_by_label.setToolTip("Choose the sites for each colour label (e.g. red → Shutterstock and Adobe Stock,\n"
                                     "green → Alamy only). Photos without a label, or with a label that has no\n"
                                     "choice, go to every ticked site. Ticks you change yourself always win.")
        self.btn_by_label.clicked.connect(lambda *_: self._label_rules())
        self.btn_reset_where = QPushButton("Reset")
        self.btn_reset_where.setToolTip("Forget the ticks you changed by hand and go back to the defaults (editorial "
                                        "photos not to Adobe Stock, your colour-label choices, else every site)")
        self.btn_reset_where.clicked.connect(lambda *_: self._reset_where())
        where_head.addWidget(self.btn_by_label)
        where_head.addWidget(self.btn_reset_where)
        lay.addLayout(where_head)
        self.where = QTableWidget(0, 1)
        self.where.verticalHeader().setVisible(False)
        self.where.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.where.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.where.setAlternatingRowColors(True)
        self.where.setMinimumHeight(150)
        self.where.horizontalHeader().sectionClicked.connect(self._toggle_column)
        self.where.itemChanged.connect(self._where_changed)
        self.where.setContextMenuPolicy(Qt.CustomContextMenu)
        self.where.customContextMenuRequested.connect(self._where_menu)
        lay.addWidget(self.where, 1)
        self._fill_sites()

        st = self.win.settings
        istock = QHBoxLayout()
        self.istock_note = QLabel("<b>iStock</b> has no FTP: its upload page takes the files you drag in, "
                                  "Creative and Editorial in separate batches.")
        self.istock_note.setWordWrap(True)
        self.btn_istock = QPushButton("Prepare iStock Folder")
        self.btn_istock.setToolTip("Copies the photos iStock takes into a new folder next to them, in Creative and\n"
                                   "Editorial folders (adjusted copies where needed), and opens it. Drag each\n"
                                   "folder into iStock's upload page. Your originals stay where they are.")
        self.btn_istock.clicked.connect(lambda *_: self.prepare_istock())
        istock.addWidget(self.istock_note, 1)
        istock.addWidget(self.btn_istock)
        lay.addLayout(istock)

        opts = QGridLayout()
        self.again = QCheckBox("Also send photos sent before")
        self.again.setToolTip("Normally a photo already sent to a site (by IPTC Tagger or StockUp) is skipped.")
        self.again.toggled.connect(lambda *_: self._show_plans())
        self.shuffle = QCheckBox("Shuffle the order, look-alikes apart")
        self.shuffle.setToolTip("Each site gets the photos in its own order, with photos that look alike (or were\n"
                                "shot one after another) kept apart, so reviewers don't see a run of near-identical\n"
                                "frames. Off: they go in the order of the list.")
        self.shuffle.setChecked(bool(st.get("upload_shuffle", True)))
        self.copies = QCheckBox("Make adjusted copies where a site needs them")
        self.copies.setToolTip("sRGB for Shutterstock and Adobe Stock, a smaller file where a site's size limit needs\n"
                               "it, standard (baseline) JPEGs for Alamy, and your resize setting. Copies are made\n"
                               "only for the sites that need them, as faithfully as possible (quality 95 or your\n"
                               "photo's own, all the metadata kept). Your originals are never changed.\n"
                               "Off: every photo goes exactly as it is saved.")
        self.copies.setChecked(bool(st.get("upload_copies", False)))
        self.anyway = QCheckBox("Send photos a site would refuse anyway")
        self.anyway.setToolTip("Photos under a site's minimum size (or too big without a copy) are normally left out\n"
                               "for that site, so they don't fail review. Tick to send them anyway.")
        self.resize_mode = QComboBox()
        for key, text in (("off", "Full size"), ("long_side", "Longest side (px)"), ("megapixels", "Megapixels")):
            self.resize_mode.addItem(text, key)
        self.resize_mode.setCurrentIndex(max(0, self.resize_mode.findData(st.get("upload_resize_mode", "off"))))
        self.resize_value = QSpinBox()
        self.resize_value.setRange(1, 100000)
        self.resize_value.setValue(int(st.get("upload_resize_value") or 6000))
        self.resize_mode.setToolTip("Adjusted copies only: make them this size for upload (never bigger, and never\n"
                                    "below a site's minimum). Your originals stay full size.")
        self.resize_value.setToolTip(self.resize_mode.toolTip())
        size_row = QHBoxLayout()
        self.resize_label = QLabel("Copies' size:")
        size_row.addWidget(self.resize_label)
        size_row.addWidget(self.resize_mode)
        size_row.addWidget(self.resize_value)
        size_row.addStretch(1)
        opts.addWidget(self.again, 0, 0)
        opts.addWidget(self.shuffle, 0, 1)
        opts.addWidget(self.anyway, 1, 0)
        opts.addWidget(self.copies, 1, 1)
        opts.addLayout(size_row, 2, 1)
        for w in (self.shuffle, self.copies, self.anyway):
            w.toggled.connect(lambda *_: self._options_changed())
        self.resize_mode.currentIndexChanged.connect(lambda *_: self._options_changed())
        self.resize_value.editingFinished.connect(lambda: self._options_changed())
        right = QHBoxLayout()
        right.addStretch(1)
        b_results = QPushButton("Results…")
        b_results.setToolTip("Import the reports you download from the sites (accepted, rejected, sales) and see\n"
                             "the acceptance rate, why photos were rejected, which keywords work and your best sellers.")
        b_results.clicked.connect(lambda *_: ResultsDialog(self).exec())
        b_logins = QPushButton("Logins…")
        b_logins.clicked.connect(lambda *_: self._logins())
        right.addWidget(b_results)
        right.addWidget(b_logins)
        opts.addLayout(right, 0, 2)
        opts.setColumnStretch(2, 1)
        lay.addLayout(opts)
        self._show_resize()

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Notes and problems during the upload show here.")
        self.log.setMaximumHeight(110)
        lay.addWidget(self.log)
        self.next_steps = QLabel()
        self.next_steps.setWordWrap(True)
        self.next_steps.setTextFormat(Qt.RichText)
        self.next_steps.hide()
        lay.addWidget(self.next_steps)

        row = QHBoxLayout()
        self.btn_ss_csv = QPushButton("Make Shutterstock CSV")
        self.btn_ss_csv.clicked.connect(lambda *_: self.win.make_shutterstock_csv(self.photos))
        self.btn_dt_csv = QPushButton("Send Dreamstime CSV")
        self.btn_dt_csv.setToolTip("Makes the Dreamstime CSV for these photos and puts it in your Dreamstime FTP folder,\n"
                                   "the only place Dreamstime reads it from. Click it once the photos show up in\n"
                                   "Dreamstime's Unfinished section: it only fills in photos that are already there.")
        self.btn_dt_csv.clicked.connect(lambda *_: self._send_dreamstime_csv())
        self.btn_csvs = QPushButton("Make Site CSVs")
        self.btn_csvs.setToolTip("The CSVs for the other sites you sent to (Adobe Stock, Depositphotos, 123RF, Pond5),\n"
                                 "with categories, editorial and releases, saved next to the photos. Upload each on\n"
                                 "its site once the photos show up there.")
        self.btn_csvs.clicked.connect(lambda *_: self._make_site_csvs())
        self.btn_receipt = QPushButton("Open Receipt")
        self.btn_receipt.setToolTip("upload_receipt.csv: every photo sent, where, when, encrypted or not")
        self.btn_receipt.clicked.connect(lambda *_: QDesktopServices.openUrl(QUrl.fromLocalFile(up.receipt_path())))
        for b in (self.btn_ss_csv, self.btn_csvs, self.btn_dt_csv, self.btn_receipt):
            b.hide()
            row.addWidget(b)
        self.btn_dt_csv.setVisible(up.login_for("dreamstime") is not None)   # any time, not only after an upload
        row.addStretch(1)
        self.btn_start = QPushButton("Start Upload")
        self.btn_start.setDefault(True)
        self.btn_pause = QPushButton("Pause")
        self.btn_stop = QPushButton("Stop")
        self.btn_close = QPushButton("Close")
        self.btn_start.clicked.connect(lambda *_: self.start())
        self.btn_pause.clicked.connect(lambda *_: self.toggle_pause())
        self.btn_stop.clicked.connect(lambda *_: self.uploader and self.uploader.stop())
        self.btn_close.clicked.connect(self.close)
        for b in (self.btn_start, self.btn_pause, self.btn_stop, self.btn_close):
            row.addWidget(b)
        lay.addLayout(row)

        self.timer = QTimer(self)
        self.timer.setInterval(300)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        self._seen_log = 0
        self._work_out_plans()
        self._tick()

    # ---- sites and what will be sent
    def _fill_sites(self):
        for widgets in self.rows.values():
            for w in widgets.values():
                if isinstance(w, QWidget):
                    w.deleteLater()
        self.rows = {}
        chosen = set(self.win.settings.get("upload_sites") or [])
        sites = up.load_sites()
        usable = [s for s in sites if s["username"] and s["password"] and s["host"]]
        others = [s["label"] for s in sites if s not in usable]
        if hasattr(self, "more"):
            self.more.deleteLater()
        self.more = QLabel((f"No agency logins yet. Click <b>Logins…</b> to add yours." if not usable else
                            f"<span style='color:{GREY}'>{len(others)} more agencies (" + ", ".join(others[:4])
                            + ("…" if len(others) > 4 else "") + ") can be added under Logins….</span>")
                           if others else "")
        self.more.setWordWrap(True)
        self.grid.addWidget(self.more, len(usable) + 1, 0, 1, 4)
        for r, s in enumerate(usable, start=1):
            name = s["name"]
            ready = True
            cb = QCheckBox(s["label"])
            cb.setChecked(ready and (name in chosen if chosen else True))
            cb.setEnabled(ready)
            login = QLabel((s["username"] + (" <span style='color:%s'>(from StockUp)</span>" % GREY
                                             if s["source"] == "StockUp" else "")) if ready else
                           f"<span style='color:{GREY}'>No login: add it under Logins…</span>")
            what = QLabel("…" if ready else "")
            what.setWordWrap(True)
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(0)
            bar.setTextVisible(True)
            bar.setFormat("")
            bar.setMinimumWidth(200)
            bar.setVisible(ready)                    # no login: nothing to show until one is added
            cb.toggled.connect(lambda *_: self._remember_sites())
            for c, w in enumerate((cb, login, what, bar)):
                self.grid.addWidget(w, r, c)
            self.rows[name] = {"cb": cb, "login": login, "what": what, "bar": bar, "site": s}
        self.grid.setColumnStretch(2, 2)
        self.grid.setColumnStretch(3, 1)
        if hasattr(self, "where"):
            self._fill_where()

    def _remember_sites(self):
        self.win.settings["upload_sites"] = [n for n, r in self.rows.items() if r["cb"].isChecked()]
        core.save_settings(self.win.settings)
        self._fill_where()
        self._show_plans()
        self._refresh_buttons()

    # ---- which photos go where
    def _chosen_sites(self) -> list[str]:
        return [n for n, r in self.rows.items() if r["cb"].isChecked()]

    def _photo_sites(self, ph) -> dict:
        """{site: (send?, why)} for one photo, from your ticks, the colour-label rules and editorial."""
        return up.choose_sites(list(self.rows), getattr(ph, "label", "") or "", bool(self.win.is_editorial(ph)),
                               self.win.settings.get("label_sites") or {}, getattr(ph, "upload_sites", None))

    def assigned(self, name: str) -> set:
        """The photos (paths) that go to this site."""
        return {ph.path for ph in self.photos if self._photo_sites(ph).get(name, (True, ""))[0]}

    def _fill_where(self):
        """One row per photo, one column per ticked site."""
        sites = self._chosen_sites()
        self._filling = True
        self.where.clear()
        self.where.setColumnCount(1 + len(sites))
        self.where.setHorizontalHeaderLabels(["Photo"] + [up.SITES[n]["label"] for n in sites])
        for c, n in enumerate(sites, start=1):
            self.where.horizontalHeaderItem(c).setToolTip(f"Click to tick or untick every photo for "
                                                          f"{up.SITES[n]['label']}")
        self.where.setRowCount(len(self.photos))
        self.where_sites = sites
        for r, ph in enumerate(self.photos):
            name = QTableWidgetItem(os.path.basename(ph.path))
            row = self.win.rows.get(ph.path)
            thumb = self.win.table.item(row, 1) if row is not None else None
            if thumb is not None and not thumb.icon().isNull():
                name.setIcon(thumb.icon())
            bits = []
            if getattr(ph, "label", ""):
                bits.append(f"{core.LABEL_NAMES.get(ph.label, ph.label)} label")
            if self.win.is_editorial(ph):
                bits.append("editorial")
            name.setToolTip((ph.title or os.path.basename(ph.path)) + ("\n" + ", ".join(bits) if bits else ""))
            if bits:
                name.setText(name.text() + "  ·  " + ", ".join(bits))
            name.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.where.setItem(r, 0, name)
            choice = self._photo_sites(ph)
            for c, n in enumerate(sites, start=1):
                on, why = choice.get(n, (True, ""))
                cell = QTableWidgetItem()
                cell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
                cell.setCheckState(Qt.Checked if on else Qt.Unchecked)
                cell.setToolTip(why)
                self.where.setItem(r, c, cell)
        hh = self.where.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for c in range(1, len(sites) + 1):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.where.setIconSize(self.win.table.iconSize() / 2 if hasattr(self.win.table, "iconSize") else
                               self.where.iconSize())
        self.where.verticalHeader().setDefaultSectionSize(max(28, self.where.iconSize().height() + 6))
        self._filling = False
        self._show_where_notes()

    def _show_where_notes(self):
        """Cells for photos a site already has, or won't take: say so in the cell."""
        if not getattr(self, "where_sites", None):
            return
        self._filling = True
        for c, n in enumerate(self.where_sites, start=1):
            p = self.plans.get(n) or {}
            sent = {x: when for x, when in p.get("sent", [])}
            refused = dict(p.get("refused", []))
            for r, ph in enumerate(self.photos):
                cell = self.where.item(r, c)
                if cell is None:
                    continue
                note = ""
                again = hasattr(self, "again") and self.again.isChecked()
                anyway = hasattr(self, "anyway") and self.anyway.isChecked()
                if ph.path in sent and not again:
                    note = "sent"
                    cell.setToolTip(f"Already sent to {up.SITES[n]['label']} ({sent[ph.path]}): skipped")
                elif ph.path in refused and not anyway:
                    note = "won't take"
                    cell.setToolTip(f"{up.SITES[n]['label']} won't take it: {refused[ph.path]}")
                cell.setText(note)
                cell.setForeground(QColor(GREY))
        self._filling = False

    def _where_changed(self, item):
        if getattr(self, "_filling", False) or item.column() == 0:
            return
        ph = self.photos[item.row()]
        name = self.where_sites[item.column() - 1]
        on = item.checkState() == Qt.Checked
        manual = dict(getattr(ph, "upload_sites", None) or {})
        manual[name] = on
        ph.upload_sites = manual
        self.win._session_changed()
        self._show_plans()

    def _set_cells(self, cells, on: bool):
        """Tick or untick several cells at once, remembering each as your choice."""
        self._filling = True
        for r, c in cells:
            cell = self.where.item(r, c)
            if cell is None:
                continue
            cell.setCheckState(Qt.Checked if on else Qt.Unchecked)
            ph = self.photos[r]
            manual = dict(getattr(ph, "upload_sites", None) or {})
            manual[self.where_sites[c - 1]] = on
            ph.upload_sites = manual
        self._filling = False
        self.win._session_changed()
        self._show_plans()

    def _toggle_column(self, c):
        if c == 0 or self.uploader is not None and self.uploader.status()["running"]:
            return
        rows = range(self.where.rowCount())
        on = not all(self.where.item(r, c).checkState() == Qt.Checked for r in rows)
        self._set_cells([(r, c) for r in rows], on)

    def _where_menu(self, pos):
        rows = sorted({i.row() for i in self.where.selectedItems()} or
                      ({self.where.rowAt(pos.y())} if self.where.rowAt(pos.y()) >= 0 else set()))
        if not rows:
            return
        n = len(rows)
        cols = range(1, len(self.where_sites) + 1)
        menu = QMenu(self)
        menu.addSection(f"{n} photo{'s' if n != 1 else ''}")
        for c, name in zip(cols, self.where_sites):
            menu.addAction(f"Only {up.SITES[name]['label']}").triggered.connect(
                lambda *_, c=c: (self._set_cells([(r, x) for r in rows for x in cols], False),
                                 self._set_cells([(r, c) for r in rows], True)))
        menu.addSeparator()
        menu.addAction("Every site").triggered.connect(lambda *_: self._set_cells([(r, x) for r in rows for x in cols], True))
        menu.addAction("No site (leave out)").triggered.connect(
            lambda *_: self._set_cells([(r, x) for r in rows for x in cols], False))
        menu.exec(self.where.viewport().mapToGlobal(pos))

    def _reset_where(self):
        for ph in self.photos:
            ph.upload_sites = None
        self.win._session_changed()
        self._fill_where()
        self._show_plans()

    def _label_rules(self):
        dlg = LabelSitesDialog(self, list(self.rows), self.win.settings.get("label_sites") or {})
        if dlg.exec() == QDialog.Accepted:
            self.win.settings["label_sites"] = dlg.rules()
            core.save_settings(self.win.settings)
            self._fill_where()
            self._show_plans()

    def _work_out_plans(self):
        """Which photos each site would get (in the background: it reads every file to recognise ones sent
        before)."""
        from_win = self.win
        names = list(self.rows)

        opts = self.opts()

        def work(paths=tuple(self.paths)):
            history, theirs = up.load_history(), up.stockup_sent()
            return {n: up.plan(paths, n, history, theirs, opts) for n in names}
        self._plan_gen = getattr(self, "_plan_gen", 0) + 1
        gen = self._plan_gen
        job = from_win.make_job("upload-plan", work)
        from_win.start_job(job, from_win.io_pool, lambda _k, res: gen == self._plan_gen and self._plans_ready(res),
                           lambda _k, msg: self.log.appendPlainText(f"Couldn't check the photos: {msg}"))

    def _plans_ready(self, plans):
        self.plans = plans
        self._show_plans()

    def _show_plans(self):
        self._show_where_notes()
        for name, r in self.rows.items():
            p = self.plans.get(name)
            if not p or not (r["site"]["username"] and r["site"]["password"]):
                continue
            mine = self.assigned(name)                     # only the photos ticked for this site
            p = {"send": [x for x in p["send"] if x in mine], "sent": [s for s in p["sent"] if s[0] in mine],
                 "left_out": [s for s in p["left_out"] if s[0] in mine],
                 "refused": [s for s in p.get("refused", []) if s[0] in mine],
                 "fixes": {k: v for k, v in p.get("fixes", {}).items() if k in mine},
                 "warn": [s for s in p.get("warn", []) if s[0] in mine]}
            send = len(p["send"]) + (len(p["sent"]) if self.again.isChecked() else 0)
            bits = [f"<b>{send}</b> to send"]
            if p["sent"] and not self.again.isChecked():
                bits.append(f"{len(p['sent'])} sent before")
            if p["left_out"]:
                bits.append(f"{len(p['left_out'])} not a JPEG")
            if p.get("refused"):
                bits.append(f"<span style='color:{theme.color('bad')}'>{len(p['refused'])} left out</span>")
            if p.get("fixes"):
                bits.append(f"{len(p['fixes'])} as adjusted cop{'ies' if len(p['fixes']) != 1 else 'y'}")
            if p.get("warn"):
                bits.append(f"<span style='color:{GREY}'>{len(p['warn'])} note{'s' if len(p['warn']) != 1 else ''}"
                            "</span>")
            tip = [f"Left out: {os.path.basename(x)}: {why}" for x, why in p.get("refused", [])[:12]]
            tip += [f"Copy: {os.path.basename(x)}: {' '.join(m)}" for x, (_o, _s, m) in list(p.get("fixes", {}).items())[:12]]
            tip += [f"Note: {os.path.basename(x)}: {m}" for x, m in p.get("warn", [])[:12]]
            if self.uploader is None:
                r["what"].setText(", ".join(bits))
                r["what"].setToolTip("\n".join(tip))
        self._refresh_buttons()

    def _unsaved(self):
        return [p for p in self.photos if p.changed or p.busy]

    def _refresh_buttons(self):
        running = bool(self.uploader and self.uploader.status()["running"])
        chosen = [n for n, r in self.rows.items() if r["cb"].isChecked()]
        unsaved = self._unsaved()
        self.warn_box.setVisible(bool(unsaved) and not running)
        if unsaved:
            n = len(unsaved)
            self.unsaved.setText(f"{n} photo{'s have' if n != 1 else ' has'} changes that aren't saved into the "
                                 "file yet. Save them first: the sites read the title, description and keywords "
                                 "from inside the photos.")
        self.btn_start.setEnabled(not running and bool(chosen) and bool(self.plans) and not unsaved)
        self.btn_pause.setEnabled(running)
        self.btn_stop.setEnabled(running)
        for r in self.rows.values():
            r["cb"].setEnabled(not running and bool(r["site"]["username"] and r["site"]["password"]))

    # ---- running
    def start(self):
        sites = [r["site"] for r in self.rows.values() if r["cb"].isChecked()]
        if not sites or self._unsaved():
            return
        per_site = {s["name"]: [x for x in self.paths if x in self.assigned(s["name"])] for s in sites}
        sites = [s for s in sites if per_site[s["name"]]]             # a site with no photos ticked: nothing to do
        if not sites:
            QMessageBox.information(self, "Upload", "No photo is ticked for any site under Which photos go where.")
            return
        total = {n: len([x for x in self.plans[n]["send"] if x in per_site[n]])
                 + (len([x for x, _w in self.plans[n]["sent"] if x in per_site[n]]) if self.again.isChecked() else 0)
                 for n in (s["name"] for s in sites) if n in self.plans}
        lines = "\n".join(f"  {up.SITES[n]['label']}: {c} photo{'s' if c != 1 else ''}" for n, c in total.items())
        marked = [p for p in self.photos if getattr(p, "ai_markers", None)]
        if marked:
            names = ", ".join(os.path.basename(p.path) for p in marked[:5]) + (" …" if len(marked) > 5 else "")
            lines += (f"\n\n⚠ {len(marked)} photo{'s carry' if len(marked) != 1 else ' carries'} AI markers in "
                      f"the file ({names}): {marked[0].ai_markers[0]}. Stock sites may refuse "
                      f"{'them' if len(marked) != 1 else 'it'} as AI generated.")
        if not os.environ.get("IPTC_TAGGER_OFFLINE") and QMessageBox.question(
                self, "Start upload", f"Send these now?\n\n{lines}") != QMessageBox.Yes:
            return
        self.uploader = up.Uploader(self.paths, sites,
                                    encrypted_only=bool(self.win.settings.get("upload_encrypted_only", False)),
                                    skip_sent=not self.again.isChecked(), opts=self.opts(), per_site=per_site)
        self.uploader.start()
        self._seen_log = 0
        self.log.clear()
        self.next_steps.hide()
        self._tick()

    def toggle_pause(self):
        if self.uploader:
            st = self.uploader.status()
            self.uploader.pause(not st["paused"])
            self._tick()

    def _tick(self):
        if self.uploader is None:
            self._refresh_buttons()
            return
        st = self.uploader.status()
        lines = []
        for name, p in st["sites"].items():
            r = self.rows.get(name)
            if not r:
                continue
            frac = min(1.0, p["bytes"] / max(1, p["total_bytes"]))
            done_all = p["state"].startswith("finished") and not p["errors"]
            r["bar"].setValue(1000 if done_all else int(frac * 1000))
            enc = {True: " · encrypted", False: " · not encrypted", None: ""}[p["encrypted"]]
            r["bar"].setFormat(f"{p['done']} of {p['total']}{enc}")
            word = STATE_WORDS.get(p["state"], p["state"])
            extra = []
            if p["skipped"]:
                extra.append(f"{p['skipped']} skipped (sent before)")
            if p.get("refused"):
                extra.append(f"{p['refused']} left out (site rules)")
            if p["current"] and p["state"] in ("uploading", "finishing", "tidying up", "making a copy"):
                extra.append(p["current"])
            r["what"].setText(f"<b>{word}</b>" + (": " + ", ".join(extra) if extra else ""))
            lines += [f"{p['label']}: {m}" for m in p["notes"] + p["errors"]]
        for m in lines[self._seen_log:]:
            self.log.appendPlainText(m)
        self._seen_log = max(self._seen_log, len(lines))
        self.btn_pause.setText("Resume" if st["paused"] else "Pause")
        if not st["running"] and not self.next_steps.isVisible():
            self._finished(st)
        self._refresh_buttons()

    def _finished(self, st):
        sent = [n for n, p in st["sites"].items() if p["done"]]
        if not sent:
            return
        auto_dt = "dreamstime" in sent and self.win.auto_send_dreamstime_csv(self.photos)
        auto_ss = ss_ticket = ""
        if "shutterstock" in sent and self.win.settings.get("shutterstock_csv_auto", True):
            auto_ss = self.win.make_shutterstock_csv(self.photos, auto=True)
            if auto_ss:
                self.log.appendPlainText(f"Made the Shutterstock CSV: {auto_ss}")
                if self.win.settings.get("shutterstock_csv_extension", True):
                    names = [os.path.basename(p) for p in self.assigned("shutterstock")]
                    ss_ticket = core.queue_csv_for_extension("shutterstock", auto_ss, names)
                    if ss_ticket:
                        self.log.appendPlainText("Handed the CSV to the Vector Studio browser extension: it applies it on "
                                                 "Shutterstock's Submit page once the photos show up there.")
        auto_p5 = ""
        if "pond5" in sent and self.win.settings.get("pond5_csv_auto", True):
            p5_photos = [p for p in self.photos if p.path in self.assigned("pond5")]
            auto_p5 = self.win.make_pond5_csv(p5_photos, auto=True) if p5_photos else ""
            if auto_p5:
                self.log.appendPlainText(f"Made the Pond5 CSV: {auto_p5}")

        def after(n):
            if n == "dreamstime" and auto_dt:
                return ("The Dreamstime CSV is sent by itself as soon as Dreamstime has taken the photos into its "
                        "Unfinished section (checked every 2 minutes). Keep IPTC Tagger open until then.")
            if n == "shutterstock" and auto_ss and ss_ticket:
                return (f"The CSV is made: <b>{os.path.basename(auto_ss)}</b>, next to the photos, and handed to the "
                        "Vector Studio browser extension. In about 5 minutes, once the photos show up on Shutterstock's "
                        "Submit page, it applies the CSV there by itself (keep Vector Studio and Firefox open). "
                        "Or click CSV there yourself and choose the file.")
            if n == "shutterstock" and auto_ss:
                return (f"The CSV is made: <b>{os.path.basename(auto_ss)}</b>, next to the photos. Wait until the "
                        "photos show up on Shutterstock's Submit page (a few minutes), then click CSV there and "
                        "choose it. That's how Shutterstock gets your categories and the editorial flag.")
            if n == "pond5" and auto_p5:
                return (f"The CSV is made: <b>{os.path.basename(auto_p5)}</b>, next to the photos. Once the photos "
                        "show up in your Pond5 uploads, go to Uploads › Apply CSV and choose it: it fills in their "
                        "titles, descriptions, keywords, location and editorial.")
            return up.SITES[n]["after"]
        steps = "".join(f"<li><b>{up.SITES[n]['label']}:</b> {after(n)}</li>" for n in sent)
        self.next_steps.setText("<b>What's left on the sites</b><ul style='margin-top:2px'>" + steps + "</ul>")
        self.next_steps.show()
        self.btn_ss_csv.setVisible("shutterstock" in sent)
        self.csv_sites = [n for n in sent if n in CSV_AFTER]
        if self.csv_sites:
            self.btn_csvs.setText("Make CSVs: " + ", ".join(up.SITES[n]["label"] for n in self.csv_sites))
        self.btn_csvs.setVisible(bool(self.csv_sites))
        self.btn_dt_csv.setVisible("dreamstime" in sent or up.login_for("dreamstime") is not None)
        if auto_dt:
            self.btn_dt_csv.setText("Send Dreamstime CSV Now")
            self.log.appendPlainText("The Dreamstime CSV will be sent by itself once Dreamstime has taken the photos in.")
        self.btn_receipt.show()
        msg = "Upload finished: " + ", ".join(f"{st['sites'][n]['done']} to {st['sites'][n]['label']}" for n in sent)
        self.win.status.setText(msg + ".")
        problems = any(st["sites"][n]["errors"] for n in st["sites"])
        if hasattr(self.win, "toast"):
            self.win.toast(msg + (" (some problems: see the Upload window)" if problems else ""),
                           "warn" if problems else "ok", 7)

    # ---- options
    def opts(self) -> dict:
        return {"copies": self.copies.isChecked(), "shuffle": self.shuffle.isChecked(),
                "send_anyway": self.anyway.isChecked(), "resize_mode": self.resize_mode.currentData(),
                "resize_value": self.resize_value.value()}

    def _show_resize(self):
        on = self.copies.isChecked()
        for w in (self.resize_label, self.resize_mode):
            w.setEnabled(on)
        self.resize_value.setEnabled(on and self.resize_mode.currentData() != "off")
        self.resize_value.setSuffix(" MP" if self.resize_mode.currentData() == "megapixels" else " px")

    def _options_changed(self):
        o = self.opts()
        st = self.win.settings
        st["upload_shuffle"], st["upload_copies"] = o["shuffle"], o["copies"]
        st["upload_resize_mode"], st["upload_resize_value"] = o["resize_mode"], o["resize_value"]
        core.save_settings(st)
        self._show_resize()
        if self.uploader is None or not self.uploader.status()["running"]:
            self._work_out_plans()

    # ---- iStock (no FTP) and the sites' CSVs
    def prepare_istock(self):
        from datetime import datetime
        base = os.path.dirname(self.paths[0]) if self.paths else os.path.expanduser("~")
        dest = core.unused_path(os.path.join(base, f"iStock upload {datetime.now():%Y-%m-%d %H-%M}"))
        opts, ed = self.opts(), {p.path: bool(self.win.is_editorial(p)) for p in self.photos}

        def work(paths=tuple(self.paths)):
            p = up.plan(paths, "istock", {}, {}, opts)
            items = [(x, ed.get(x, False), *(p["fixes"].get(x, (set(), 1.0, []))[:2])) for x in p["send"]]
            if not items:
                return {"creative": 0, "editorial": 0, "folder": "", "plan": p}
            return dict(prep.prepare_istock(items, dest), plan=p)
        self.btn_istock.setEnabled(False)
        self.btn_istock.setText("Preparing…")
        job = self.win.make_job("istock-folder", work)
        self.win.start_job(job, self.win.io_pool, lambda _k, res: self._istock_ready(res),
                           lambda _k, msg: self._istock_ready({"error": msg}))

    def _istock_ready(self, res):
        self.btn_istock.setEnabled(True)
        self.btn_istock.setText("Prepare iStock Folder")
        if res.get("error"):
            self.log.appendPlainText(f"iStock: the folder couldn't be made: {res['error']}")
            return
        p = res["plan"]
        for x, why in p["refused"]:
            self.log.appendPlainText(f"iStock: {os.path.basename(x)} left out: {why}")
        for x in p["left_out"]:
            self.log.appendPlainText(f"iStock: {os.path.basename(x[0])} left out: {x[1]}")
        n = res["creative"] + res["editorial"]
        if not n:
            self.log.appendPlainText("iStock: no photos to put in the folder.")
            return
        self.log.appendPlainText(f"iStock: {res['creative']} creative and {res['editorial']} editorial photos are in "
                                 f"{res['folder']}. In iStock's upload page, start a Creative batch and drag the "
                                 "Creative folder in, then an Editorial batch for the Editorial folder. iStock reads "
                                 "the title and keywords saved in the photos.")
        self.istock_folder = res["folder"]
        if not os.environ.get("IPTC_TAGGER_OFFLINE"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(res["folder"]))

    def _make_site_csvs(self):
        import site_files
        folder = os.path.dirname(self.photos[0].path)
        try:
            files = site_files.write_site_csvs(folder, self.win._csv_rows(self.photos), self.csv_sites,
                                               ss_text=self.win.settings.get("shutterstock_text", "title"),
                                               dt_tidy=bool(self.win.settings.get("dreamstime_tidy_csv", True)),
                                               pond5_price=self.win.pond5_price())
        except OSError as e:
            QMessageBox.warning(self, "Make site CSVs", f"The CSVs couldn't be made: {e}")
            return
        self.log.appendPlainText("Saved " + ", ".join(os.path.basename(f) for f in files) + f" in {folder}. Upload "
                                 "each on its site once the photos show up there.")
        if not os.environ.get("IPTC_TAGGER_OFFLINE"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _send_dreamstime_csv(self):
        if self.win.send_dreamstime_csv_for(self.photos, parent=self):
            self.log.appendPlainText("Sent the Dreamstime CSV to your Dreamstime FTP folder.")

    def _logins(self):
        if LoginsDialog(self, self.win.settings).exec():
            self._fill_sites()
            self._work_out_plans()

    def closeEvent(self, e):
        if self.uploader and self.uploader.status()["running"]:
            if not os.environ.get("IPTC_TAGGER_OFFLINE") and QMessageBox.question(
                    self, "Stop the upload?", "The upload is still running. Stop it and close? (A photo that's "
                    "half sent is removed from the site.)") != QMessageBox.Yes:
                e.ignore()
                return
            self.uploader.stop()
        self.timer.stop()
        super().closeEvent(e)


class SiteCsvDialog(QDialog):
    """Export CSV… : tick the stock sites, and each gets its own CSV with categories picked for every photo."""

    def __init__(self, parent, count: int, settings: dict, folder: str):
        import site_files
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Export CSV for your stock sites")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        head = QLabel(f"<b>{count} photo{'s' if count != 1 else ''}.</b> Each site you tick gets its own CSV, in "
                      "the format that site asks for. Categories are picked for every photo (the AI's choice "
                      "first), so you don't have to. They're shown in the side panel.")
        head.setWordWrap(True)
        lay.addWidget(head)
        chosen = set(settings.get("csv_sites") or ["shutterstock", "adobe"])
        self.boxes = {}
        grid = QGridLayout()
        for r, (key, label, what) in enumerate(site_files.SITE_CSVS):
            cb = QCheckBox(label)
            cb.setChecked(key in chosen)
            cb.toggled.connect(lambda *_: self._update())
            note = QLabel(what)
            note.setStyleSheet(f"color:{GREY}")
            grid.addWidget(cb, r, 0)
            grid.addWidget(note, r, 1)
            self.boxes[key] = cb
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        row = QHBoxLayout()
        row.addWidget(QLabel("Save in:"))
        self.where = QLineEdit(folder)
        row.addWidget(self.where, 1)
        pick = QPushButton("Choose…")
        pick.clicked.connect(lambda *_: self._choose())
        row.addWidget(pick)
        lay.addLayout(row)
        tip = QLabel("Named by site, date and time, like shutterstock_2026-11-10_08-18.csv, so a later export never "
                     "replaces an earlier one. Upload the photos to a site first, then its CSV there.")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color:{GREY}")
        lay.addWidget(tip)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self._update()

    def _choose(self):
        from PySide6.QtWidgets import QFileDialog
        d = QFileDialog.getExistingDirectory(self, "Save the CSVs in", self.where.text())
        if d:
            self.where.setText(d)

    def chosen(self) -> list[str]:
        return [k for k, cb in self.boxes.items() if cb.isChecked()]

    def folder(self) -> str:
        return self.where.text().strip()

    def _update(self):
        n = len(self.chosen())
        b = self.buttons.button(QDialogButtonBox.Ok)
        b.setEnabled(n > 0)
        b.setText(f"Make {n} CSV{'s' if n != 1 else ''}" if n else "Make CSVs")

    def _accept(self):
        self.settings["csv_sites"] = self.chosen()
        core.save_settings(self.settings)
        self.accept()


class ResultsDialog(QDialog):
    """Results: import the sites' reports and see what's accepted, rejected and sells, site by site."""

    def __init__(self, parent):
        import site_results as sr
        super().__init__(parent)
        self.sr = sr
        self.setWindowTitle("Results from the stock sites")
        self.resize(820, 640)
        lay = QVBoxLayout(self)
        head = QLabel("Download a report from a site (accepted and rejected files, or sales and earnings) as CSV and "
                      "import it here. Photos are matched to the ones you sent by file name, so their keywords "
                      "count too. Importing the same report again changes nothing.")
        head.setWordWrap(True)
        lay.addWidget(head)
        row = QHBoxLayout()
        row.addWidget(QLabel("Site:"))
        self.site = QComboBox()
        self.site.addItem("Work it out from the file", "")
        for k, label in sr.SITES.items():
            self.site.addItem(label, k)
        row.addWidget(self.site)
        b = QPushButton("Import report…")
        b.clicked.connect(lambda *_: self._import())
        row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(False)
        lay.addWidget(self.view, 1)
        self.note = QLabel()
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self._show()

    def _show(self):
        self.view.setHtml(self.sr.summary_html())

    def _import(self):
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(self, "Choose a site report", os.path.expanduser("~"),
                                              "Reports (*.csv *.tsv *.txt);;All files (*)")
        if path:
            self.import_file(path)

    def import_file(self, path: str):
        try:
            r = self.sr.import_report(path, self.site.currentData() or None)
        except (OSError, ValueError) as e:
            self.note.setText(f"<span style='color:{theme.color('bad')}'>{e}</span>")
            return None
        self.note.setText(f"{r['file']} was imported already ({r['label']})." if r["already"] else
                          f"Imported {r['file']} for {r['label']}: {r['photos']} photos, {r['matched']} matched to "
                          "photos you sent.")
        self._show()
        return r
