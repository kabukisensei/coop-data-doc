"""Scoped offline evidence: declarations never upgrade observed gaps to certainty."""

from __future__ import annotations

import json
import re
from pathlib import Path

from coop_data_doc.config import Config, ParseWarning
from coop_data_doc.crawler import FileInventory, FileKind, _matches
from coop_data_doc.graph.model import LineageGraph, Node, NodeType
from coop_data_doc.layering import prune_schemas

# An object a live snapshot listed but could not read (the manifest's `unread`).
SNAPSHOT_UNREAD = "snapshot_object_unread"

# These omissions can remove previously documented objects. Refuse publication
# even in non-strict mode, rather than interpret inaccessible source as deletion.
OMISSION_CATEGORIES = frozenset(
    {"crawl_incomplete", "file_unreadable", "file_too_large", "symlink_escape", SNAPSHOT_UNREAD}
)

# The manifest `snapshot` leaves in a live source's folder. Named here, not imported:
# the offline pipeline never loads the database-connected module.
_SNAPSHOT_MANIFEST = ".coop-data-doc-snapshot.json"
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# The generation of a manifest that is there but is not UTF-8 text. It starts with
# a lone surrogate, which no strict decode yields, so it equals no manifest's text
# and is never ``None`` (no manifest).
_UNDECODABLE_MANIFEST = "\udcff not UTF-8 text"
# Where `snapshot` writes each kind of object, and its file-name escape (%XX per
# UTF-8 byte). Named here for the same reason; a test holds both to live.py's.
_SNAPSHOT_FOLDERS = {
    "table": "Tables",
    "view": "Views",
    "procedure": "Stored Procedures",
    "function": "Functions",
    "trigger": "Triggers",
}
_UNSAFE = frozenset('<>:"/\\|?*%') | {chr(c) for c in range(32)}


def snapshot_is_of(manifest: object, server: str, database: str) -> bool:
    """True when a snapshot manifest says it was read from this server and database.

    A snapshot folder outlives a config edit: when a live source is repointed at
    another database (or server) but keeps its folder, the folder still holds the
    previous database's objects. Its date is then not a read of the configured
    database, and its age does not make the new target fresh. A manifest without
    both names (an older tool wrote it) matches nothing. Names compare trimmed and
    case-insensitively, as SQL Server and DNS read them."""
    if not isinstance(manifest, dict):
        return False
    recorded = (manifest.get("server"), manifest.get("database"))
    if not all(isinstance(value, str) and value.strip() for value in recorded):
        return False
    return (recorded[0].strip().casefold(), recorded[1].strip().casefold()) == (
        server.strip().casefold(),
        database.strip().casefold(),
    )


def _snapshot_file(schema: str, name: str, kind: str) -> str:
    """The file `snapshot` writes an object to, relative to the source's folder."""

    def encode(part: str, dot: bool) -> str:
        encoded = "".join(
            "".join(f"%{b:02X}" for b in ch.encode("utf-8")) if ch in _UNSAFE or (dot and ch == ".") else ch
            for ch in part
        )
        if encoded.endswith((" ", ".")):
            encoded = encoded[:-1] + f"%{ord(encoded[-1]):02X}"
        return encoded

    file = f"{encode(schema, True)}.{encode(name, False)}.sql"
    folder = _SNAPSHOT_FOLDERS.get(kind)
    return f"{folder}/{file}" if folder else file


def _repos_selecting(config: Config, folder: Path, file: str) -> list[str]:
    """Keys of the configured repos whose crawl would read ``folder / file``.

    Not only the live source's own repo: a second repo over the same folder (or a
    parent of it) with its own globs documents files the first one leaves out. The
    crawler's rule, per root: the path relative to that root has no hidden part,
    passes ``include`` and matches no ``exclude``."""
    target = folder / file
    selecting = []
    for key in sorted(config.repos):
        repo = config.repos[key]
        try:
            relative = target.relative_to(config.repo_root(key)).as_posix()
        except ValueError:
            continue  # not under this root
        if any(part.startswith(".") for part in relative.split("/")):
            continue
        if _matches(relative, repo.include) and not _matches(relative, repo.exclude):
            selecting.append(key)
    return selecting


def _snapshot_generation(text: str | None) -> int | str | None:
    """What tells this write of a snapshot manifest from every other write of it.

    The ``generation`` number the snapshot writer gives each manifest it writes,
    the unfinished one included: no two writes into a folder share it. The text
    does not do that on its own, since ``taken_at`` is to the second and a second
    snapshot of an unchanged database within that second writes the same text. A
    manifest without the number (a tool from before it wrote it, or text that is
    not a JSON object) has only its text to go by, so that is what is compared
    for it; it never equals a number. ``None``: no manifest text."""
    if text is None:
        return None
    try:
        manifest = json.loads(text)
    except ValueError:
        return text
    generation = manifest.get("generation") if isinstance(manifest, dict) else None
    if isinstance(generation, int) and not isinstance(generation, bool):
        return generation
    return text


def snapshot_generations(config: Config) -> dict[str, int | str | None]:
    """The generation of each live source's snapshot manifest as it is now, by source name.

    Taken BEFORE the crawl and handed to ``snapshot_omissions`` after it. Every
    snapshot rewrites the manifest before it touches a file and again when it is
    done, each time with a ``generation`` no earlier write has
    (``_snapshot_generation``), so the same generation on both sides of the crawl
    means the files the crawl listed and the ``unread`` list are one snapshot's.
    ``None``: no manifest that can be read as text (not there, or it cannot be
    opened). A manifest that is there but is not UTF-8 text is never ``None``:
    it is not "no manifest". A UTF-8 byte-order mark is read past."""
    generations: dict[str, int | str | None] = {}
    for source_name in sorted(config.live_sources):
        repo = config.repos.get(config.live_sources[source_name].repo)
        if repo is None:
            continue
        path = (config.base_dir / Path(repo.path).expanduser()) / _SNAPSHOT_MANIFEST
        try:
            generations[source_name] = _snapshot_generation(path.read_text(encoding="utf-8-sig"))
        except ValueError:  # UnicodeDecodeError: there, but not text
            generations[source_name] = _UNDECODABLE_MANIFEST
        except OSError:
            generations[source_name] = None
    return generations


def _manifest_unreadable(source_name: str, repo: str, why: object) -> ParseWarning:
    """The ``file_unreadable`` warning for a live source's manifest that is there
    but whose ``unread`` list cannot be read (``snapshot_omissions``)."""
    return ParseWarning(
        file=_SNAPSHOT_MANIFEST,
        message=(
            f"could not read the snapshot manifest of live source '{source_name}' in "
            f"repo '{repo}' ({why}); the objects its last read "
            f"left out are unknown, so the files there are not a complete read"
        ),
        category="file_unreadable",
    )


def snapshot_omissions(
    config: Config,
    unreadable: list[ParseWarning] | None = None,
    crawled: dict[str, int | str | None] | None = None,
    days: dict[str, str] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Objects each live source's last read listed but could not read, by repo key.

    The manifest's ``unread`` entries (the sign-in saw no definition or no columns,
    or two names differ only by case), each with the ``file`` it would be in. Such
    an object has no file, so the crawl cannot tell it from one that was dropped;
    the manifest is the only record that the database still has it. An object that
    was dropped is not listed at all, so its absence is a deletion and is not here.

    Only objects the config documents count: some configured repo's crawl would
    read the file (any repo whose root holds it, by that repo's include and
    exclude globs on the path relative to its root, not only the live source's
    own repo) and the schema passes ``ignore_schemas`` / ``include_schemas``
    (the rule ``prune_schemas`` applies). A manifest that is not there, or that
    another server or database wrote, says nothing about this database and
    yields nothing, as it shows no read date. A UTF-8 byte-order mark (Windows
    tools write one) is read past.

    A manifest that is there but cannot be opened (permission denied, a locked
    file), is not UTF-8 text, or is not a JSON object (empty, truncated) is
    different: its ``unread`` list is unknown, not empty. It yields nothing here
    either, and a ``file_unreadable`` warning is appended to ``unreadable`` so
    the run stops at the same gate as a source file that could not be read.
    Trusting an empty list would publish whatever that snapshot left out as
    deleted.

    A manifest with no ``taken_at`` is the one a snapshot puts down before it
    writes and removes files; the finished one replaces it last. Found by a run,
    it means a snapshot is still writing or stopped part way (its last write
    failed, it was killed): files that were to go may be gone already, and the
    ``unread`` list that would say which of them the database still has was never
    written. It is recognized before the server and database are compared, since
    it names neither, and yields nothing plus a ``crawl_incomplete`` warning in
    ``unreadable``: the run is rejected until a snapshot finishes.

    ``crawled`` is ``snapshot_generations`` as it was before this run's crawl. A
    manifest whose generation is no longer that one was rewritten while the crawl
    ran: a snapshot started or finished in between, so the files the crawl listed
    and this ``unread`` list are not one snapshot's. A recovery that finishes
    right after the crawl would otherwise hand an empty list to an inventory that
    lacks the object, and the object would be published as deleted. It is the
    generation that is compared, not the text: a recovery within the second of
    the snapshot the run began under writes the same text. Such a source
    yields nothing and a ``crawl_incomplete`` warning is appended to
    ``unreadable``: the run is rejected and the next one reads one snapshot.

    ``days`` receives the day each live source's repo was read from its dev
    database, by repo key, from the same read of the same manifest the list
    comes from and only once that manifest has passed every check above. A
    separate read for the date could open a later snapshot than the one this
    list is from, and the docs would give a complete read the date of a partial
    one. The day only (``YYYY-MM-DD``, UTC), so a second read on the same day
    leaves the docs byte-identical. A source that yields no list above shows no
    date either: an unknown age is never shown as a date, and a manifest another
    server or database wrote (the source was repointed and not read again yet)
    is not a read of this database. Two live sources in one repo show the older
    read."""
    omissions: dict[str, list[dict[str, str]]] = {}
    for source_name in sorted(config.live_sources):
        source = config.live_sources[source_name]
        repo = config.repos.get(source.repo)
        if repo is None:
            continue
        path = (config.base_dir / Path(repo.path).expanduser()) / _SNAPSHOT_MANIFEST
        try:
            text: str | None = path.read_text(encoding="utf-8-sig")
        except (FileNotFoundError, NotADirectoryError):
            text = None
        except ValueError:  # UnicodeDecodeError: there, but not text
            if unreadable is not None:
                unreadable.append(_manifest_unreadable(source_name, source.repo, "not UTF-8 text"))
            continue
        except OSError as exc:
            if unreadable is not None:
                unreadable.append(_manifest_unreadable(source_name, source.repo, exc.strerror or exc))
            continue
        if crawled is not None and crawled.get(source_name) != _snapshot_generation(text):
            # the one read the list below would come from is not the manifest the
            # crawl started under: never pair a newer list with an older inventory
            if unreadable is not None:
                unreadable.append(
                    ParseWarning(
                        file=_SNAPSHOT_MANIFEST,
                        message=(
                            f"the snapshot of live source '{source_name}' in repo '{source.repo}' "
                            f"changed while this run was reading its files (a `coop-data-doc snapshot` "
                            f"ran at the same time), so the files read and the snapshot's list of "
                            f"unread objects are not from one snapshot. Run again"
                        ),
                        category="crawl_incomplete",
                    )
                )
            continue
        if text is None:
            continue
        try:
            manifest = json.loads(text)
        except ValueError:
            manifest = None
        if not isinstance(manifest, dict):
            # there, but empty, truncated or not an object: its list is unknown
            if unreadable is not None:
                unreadable.append(_manifest_unreadable(source_name, source.repo, "not a JSON object"))
            continue
        if (
            isinstance(manifest, dict)
            and isinstance(manifest.get("files"), list)
            and manifest.get("taken_at") is None
        ):
            # The manifest a snapshot puts down before it writes and removes files.
            # It names no server or database, so it has to be recognized before
            # the check below, which would pass over it as someone else's.
            if unreadable is not None:
                unreadable.append(
                    ParseWarning(
                        file=_SNAPSHOT_MANIFEST,
                        message=(
                            f"the last snapshot of live source '{source_name}' in repo '{source.repo}' "
                            f"did not finish (its manifest has no taken_at): files may already be "
                            f"removed or not yet written, and the objects it could not read are not "
                            f"recorded, so the files there are not a complete read. Run "
                            f"`coop-data-doc snapshot` again"
                        ),
                        category="crawl_incomplete",
                    )
                )
            continue
        if not snapshot_is_of(manifest, source.server, source.database):
            continue
        taken = manifest.get("taken_at")
        day = taken[:10] if isinstance(taken, str) else ""
        if days is not None and _DAY.fullmatch(day):
            days[source.repo] = min(day, days.get(source.repo, day))
        unread = manifest.get("unread")
        for item in unread if isinstance(unread, list) else []:
            if not isinstance(item, dict):
                continue
            schema, name, kind = item.get("schema"), item.get("name"), item.get("type")
            if not (isinstance(schema, str) and isinstance(name, str) and isinstance(kind, str)):
                continue
            file = _snapshot_file(schema, name, kind)
            if kind in _SNAPSHOT_FOLDERS and not _repos_selecting(
                config, config.repo_root(source.repo), file
            ):
                continue
            probe = LineageGraph()
            probe.add_node(
                Node(
                    id=f"view:{schema}.{name}",
                    node_type=NodeType.VIEW,
                    name=name,
                    schema_name=schema,
                    source_file=file,
                )
            )
            if prune_schemas(probe, config.ignore_schemas, config.include_schemas):
                continue
            omissions.setdefault(source.repo, []).append(
                {
                    "schema": schema,
                    "name": name,
                    "type": kind,
                    "why": str(item.get("why") or ""),
                    "file": file,
                }
            )
    return {
        key: sorted(items, key=lambda i: (i["file"], i["schema"], i["name"], i["type"], i["why"]))
        for key, items in sorted(omissions.items())
    }


def snapshot_omission_warnings(
    config: Config, omissions: dict[str, list[dict[str, str]]]
) -> list[ParseWarning]:
    """One ``snapshot_object_unread`` warning per object ``omissions`` names.

    ``omissions`` is the run's one ``snapshot_omissions`` read, the same one its
    coverage was computed from. Reading the manifest again here could see a later
    snapshot than the one the crawled files and the coverage came from, and so
    drop the warning for an object this run did not read. A build or check long
    after the snapshot still reports what that snapshot's own console output did.

    The way out it names is the ``exclude`` of every repo that reads the file,
    which need not be the live source's own repo (``config`` is read for that
    only; the manifest is not read here)."""
    found = []
    for key, items in omissions.items():
        for item in items:
            readers = _repos_selecting(config, config.repo_root(key), item["file"]) or [key]
            excludes = ", ".join(f"repos.{reader}.exclude" for reader in readers)
            found.append(
                ParseWarning(
                    file=item["file"],
                    message=(
                        f"the dev database lists {item['type']} {item['schema']}.{item['name']} but the "
                        f"last snapshot could not read it ({item['why'] or 'no reason recorded'}), so it "
                        f"is not in the docs. Run `coop-data-doc snapshot` again once it can be read, or "
                        f"leave it out of what is documented ({excludes}, ignore_schemas)"
                    ),
                    category=SNAPSHOT_UNREAD,
                )
            )
    return found


def source_coverage(
    config: Config,
    inventory: FileInventory,
    warnings: list[ParseWarning],
    snapshot_unread: dict[str, list[dict[str, str]]],
    snapshot_days: dict[str, str],
) -> dict:
    """``snapshot_unread`` and ``snapshot_days`` are the run's one ``snapshot_omissions``
    read: the unread list and the read date of one manifest (never read here)."""
    sources = {}
    for key in sorted(set(config.repos) | {"sql", "powerbi"}):
        entries = [entry for entry in inventory.entries if entry.repo_key == key]
        if key in {"sql", "powerbi"} and key not in config.repos:
            entries = [
                entry for entry in inventory.entries if (entry.kind == FileKind.SQL_FILE) == (key == "sql")
            ]
        declaration = config.coverage.get(key)
        repo = config.repos.get(key)
        sources[key] = {
            "declared": declaration.state if declaration else "unknown",
            "scope": declaration.scope if declaration else "",
            "availability": "local" if repo or entries else "missing",
            "files": len(entries),
            "include": sorted(repo.include) if repo else [],
            "exclude": sorted(repo.exclude) if repo else [],
        }
        if key in snapshot_days:
            # only on a live source's repo, so every other estate's graph is unchanged
            sources[key]["live_snapshot"] = snapshot_days[key]
        if key in snapshot_unread:
            # only when that read left a documented object out: it was not a complete read
            sources[key]["live_snapshot_unread"] = snapshot_unread[key]
    return {
        "sources": sources,
        "layers": {
            name: {
                "declared": config.coverage.get(f"layer:{name}").state
                if config.coverage.get(f"layer:{name}")
                else "unknown",
                "configured": f"layer:{name}" in config.coverage,
                "scope": config.coverage.get(f"layer:{name}").scope
                if config.coverage.get(f"layer:{name}")
                else "",
            }
            for name in ("bronze", "silver", "gold")
        },
        "include_schemas": sorted(config.include_schemas),
        "ignore_schemas": sorted(config.ignore_schemas),
        "observed": "degraded"
        if snapshot_unread or any(w.category in OMISSION_CATEGORIES for w in warnings)
        else "scanned",
    }


def evidence_summary(graph: LineageGraph, node: Node | None = None) -> dict:
    """Empty traversal results describe only known edges, never estate-wide absence."""
    states = set()
    # A clean report/measure cannot establish complete impact while another
    # part of its selected estate has unresolved or opaque upstream evidence.
    nodes = graph.nodes.values()
    for item in nodes:
        meta = item.metadata
        if not item.source_file and item.node_type.value in {
            "bronze_table",
            "silver_table",
            "gold_table",
            "view",
            "stored_proc",
        }:
            states.add("unknown")
        if meta.get("external_source"):
            states.add("external")
        if any(
            meta.get(key)
            for key in (
                "unresolved",
                "skipped",
                "partition_source_unresolved",
                "declared_model_unresolved",
                "pbix_model_opaque",
            )
        ):
            states.add("unresolved")
        if any(r.get("method") == "fuzzy" for r in meta.get("source_resolutions", {}).values()):
            states.add("partial")
        if (
            any(
                meta.get(key)
                for key in (
                    "dynamic_sql_untraced",
                    "dax_refs_heuristic",
                    "columns_unresolved",
                    "cache_source_unverified",
                )
            )
            or meta.get("parse_quality") == "regex_fallback"
        ):
            states.add("partial")
    coverage = graph.coverage
    sources = coverage.get("sources", {})
    if not sources or any(s.get("declared", "unknown") == "unknown" for s in sources.values()):
        states.add("unknown")
    for layer in coverage.get("layers", {}).values():
        if layer.get("configured") and layer.get("declared") != "complete":
            states.add(layer.get("declared", "unknown"))
    for source in sources.values():
        if not source.get("files") and source.get("availability") == "local":
            states.add("unknown")
        if source.get("availability") == "missing" or source.get("declared") == "missing":
            states.add("missing")
        if source.get("declared") in {"partial", "external"}:
            states.add(source["declared"])
    if coverage.get("observed") in {"degraded", "incomplete"}:
        states.add("partial")
    complete = bool(sources) and not states and coverage.get("observed") == "scanned"
    state = next(
        (s for s in ("unresolved", "missing", "partial", "unknown", "external") if s in states),
        "complete" if complete else "unknown",
    )
    return {
        "state": state,
        "states": sorted(states) if states else [state],
        "complete": complete,
        "impact_scope": "observed_graph",
        "empty_result_means": "no observed links; does not verify absence outside the declared and parsed scope",
        "coverage": coverage or {"observed": "unknown"},
        "provenance": {
            "origin": "local_source" if node.source_file else "declared_reference",
            "source_file": node.source_file,
            "metadata": node.metadata,
        }
        if node
        else {},
    }


def coverage_markdown(graph: LineageGraph) -> str:
    from coop_data_doc.render.markdown import _cell

    lines = [
        "## Evidence coverage",
        "",
        "Lineage describes observed local files. Empty links do not prove zero impact.",
        "",
        "| Source / layer | Declared coverage | Availability / scope |",
        "| --- | --- | --- |",
    ]
    for key, source in sorted(graph.coverage.get("sources", {}).items()):
        read = source.get("live_snapshot")
        scope = _cell(source.get("scope", ""))
        if read:
            scope = f"{scope}; read from the dev database on {_cell(read)}".lstrip("; ")
        lines.append(
            f"| {_cell(key)} | {_cell(source['declared'])} | {_cell(source['availability'])}: {scope} |"
        )
    for name, layer in sorted(graph.coverage.get("layers", {}).items()):
        lines.append(
            f"| layer:{_cell(name)} | {_cell(layer['declared'])} | {_cell(layer.get('scope', ''))} |"
        )
    if not graph.coverage:
        lines.append("| estate | unknown | legacy graph without coverage evidence |")
    return "\n".join(lines) + "\n"
