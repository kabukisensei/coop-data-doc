"""The vendored lineage screen (pbi-doc-generator, MIT): the script is the
upstream file byte for byte, its licence ships next to it, and nothing in the
folder points at the internet (hard rule 2: the portal works over file://)."""

import hashlib
from pathlib import Path

ASSETS = Path(__file__).parents[1] / "src" / "coop_data_doc" / "templates" / "assets" / "lineage"

# sha256 of lineage_widget.js at pbi-doc-generator commit d698606
WIDGET_SHA256 = "21fc9dff60262b8d855f0aff02415f6e0bb790fcfbd98c40ac19fd925df14d4b"


def test_vendored_widget_is_the_upstream_file_byte_for_byte():
    widget = ASSETS / "lineage_widget.js"
    assert hashlib.sha256(widget.read_bytes()).hexdigest() == WIDGET_SHA256


def test_vendored_screen_keeps_its_mit_notice_and_copyright():
    notice = (ASSETS / "LICENSE-pbi-doc-generator.txt").read_text(encoding="utf-8")
    assert "MIT License" in notice
    assert "Copyright (c) 2024-2026 Rien Scheerlinck" in notice
    assert "Permission is hereby granted, free of charge" in notice
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in notice
    # the cut-down stylesheet names where it came from and where the licence is
    css = (ASSETS / "lineage_widget.css").read_text(encoding="utf-8")
    assert "LICENSE-pbi-doc-generator.txt" in css.split("*/", 1)[0]


def test_vendored_screen_names_no_outside_address():
    files = sorted(p for p in ASSETS.iterdir() if p.is_file())
    assert {p.name for p in files} >= {
        "LICENSE-pbi-doc-generator.txt",
        "lineage_widget.css",
        "lineage_widget.js",
    }
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, path.name
        assert "@import" not in text and "url(" not in text, path.name


def test_vendored_screen_is_inside_the_package_the_wheel_ships():
    # pyproject's wheel target ships the whole src/coop_data_doc package, and the
    # sdist ships src/: the folder has to sit inside the package to be in both.
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'packages = ["src/coop_data_doc"]' in pyproject
    import coop_data_doc

    package = Path(coop_data_doc.__file__).resolve().parent
    assert (package / "templates" / "assets" / "lineage" / "LICENSE-pbi-doc-generator.txt").is_file()
