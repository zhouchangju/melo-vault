"""Project a bounded batch of catalog evidence for local curation."""

import json
from datetime import UTC, datetime

from . import catalog, db, mixes
from .mix_spec import MixSpec, canonical_scene


def _memberships(track):
    current = {row["playlist_id"] for row in track["memberships"]["current"]}
    lists = {}
    for row in track["memberships"]["history"]:
        entry = lists.setdefault(row["playlist_id"], {
            "playlist_id": row["playlist_id"], "names": {}, "current": row["playlist_id"] in current,
        })
        entry["names"][row["name"]] = None
        entry.update(name=row["name"], last_observed=row["snapshot_at"], liked=row["liked"])
    return [entry | {"names": list(entry["names"])} for entry in lists.values()]


def _context_row(track, evidence):
    tel = evidence.telemetry
    return {
        field: track[field]
        for field in ("key", "title", "artists", "album", "year", "duration", "genre", "rating", "starred")
    } | {
        "playable": evidence.playable, "liked": evidence.liked,
        "memberships": _memberships(track),
        "play_count": evidence.plays if evidence.plays or track["play_count"] is not None else None,
        "last_played": evidence.last_played.isoformat() if evidence.last_played else None,
        "early_stops": evidence.early_stops,
        "collections": list(evidence.collections),
        "feedback_history_count": evidence.feedback_history_count,
        "behavior": {
            field: tel[field]
            for field in (
                "sessions", "online_plays", "offline_plays", "total_listened_ms", "completion_rate",
                "quick_skips", "replays", "seek_backs", "lyrics_views", "time_buckets", "scene_plays",
            )
        } if tel.get("sessions") else None,
        "tags": sorted({row["tag"] for row in evidence.annotations if row["tag"]}),
        "classification": evidence.classification,
        "audio": evidence.audio,
        "feedback": [
            {field: row[field] for field in ("action", "scene", "recorded_at", "expires_at")}
            for row in sorted(evidence.feedback, key=lambda row: (row["scene"], row["action"]))
        ],
    }


def context_command(args, conn):
    """Use the same evidence as rule mixes without exposing connector metadata."""
    if args.offset < 0 or not 1 <= args.limit <= 100:
        raise ValueError("曲库批次需要非负偏移和 1 至 100 首曲目")
    spec = MixSpec.validate(mixes._read_spec(args.spec)) if args.spec is not None else None
    scene = canonical_scene(args.scene) if args.scene is not None else spec.scene if spec else ""
    now = datetime.now(UTC)
    with db.transaction(conn, write=False):
        library = catalog.tracks(conn, server_key=args.server_key)
        server_key = mixes._evidence_server(
            conn, {row["server_key"] for row in library if row["server_key"] is not None}, args.server_key,
        )
        tracks = {row["key"]: row for row in library}
        selected = sorted(tracks)
        warnings = []
        reasons = {}
        include_local = args.server_key is None
        if spec is not None:
            result = mixes.generate(
                conn, spec.json() | {"scene": scene}, now=now.astimezone(), tracks=library,
                server_key=server_key, include_local=include_local,
            )
            reasons = {row["key"]: row["reasons"] for row in result["items"]}
            selected = list(reasons)
            warnings = result["warnings"]
        end = args.offset + args.limit
        batch = [tracks[key] for key in selected[args.offset:end]]
        current = MixSpec.validate(spec.json() | {"scene": scene}) if spec else MixSpec(scene=scene)
        collected = mixes.collect_evidence(
            conn, batch, current, now, server_key=server_key, include_local=include_local,
        )

    items = []
    for row in batch:
        item = _context_row(row, collected[row["key"]])
        if spec is not None:
            item["reasons"] = reasons[row["key"]]
        items.append(item)
    return {
        "scene": scene, "offset": args.offset, "total": len(selected),
        "next_offset": end if end < len(selected) else None,
        "items": items, "warnings": warnings,
    }


def render_context(result):
    return "本地曲库选曲上下文\n" + json.dumps(result, ensure_ascii=False, indent=2)
