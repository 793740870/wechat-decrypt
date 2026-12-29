"""Structured history for MCP and JSON CLI. Reads through the existing account backend."""

import hashlib
import json
from collections import Counter
from pathlib import Path
import re
import sys

sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parent)]
import chat_archive
import contacts
import db
import history_core
import history_native
import mcp_media
import media_manifest
import message
import moments
import query
import received_files


class Source:
    def __init__(self):
        self.account = ["wechat", db.get_my_wxid(), db.find_data_dir()]
        self.candidates = db._message_db_candidates(self.account[-1])
        if set(self.candidates) != set(db.get_message_dbs()):
            db.reset_caches()
        self.names = db.get_name2id()
        self.coverage = {"shards": [], "missing_shard_numbers": [], "source": "wechat"}
        self.media_rows = {}
        self.files = {}

    def resolve(self, names):
        ids = set()
        for name in names:
            matches = contacts.find_contact(name, self.names) if name.strip() else []
            if len(matches) != 1:
                raise ValueError(
                    "Specify one exact wxid per chat. Candidates: " + str([m[1:] for m in matches[:10]])
                )
            ids.add(matches[0][1])
        return sorted(ids)

    def rows(self, targets, since, until, action):
        numbers = set()
        for path, tables in query._msg_dbs_tables():
            shard = Path(path).name
            self.coverage["shards"].append(shard)
            match = re.fullmatch(r"message_(\d+)\.db", shard)
            if match:
                numbers.add(int(match[1]))
            choices = sorted(
                t for t in tables if t.startswith("Msg_") and (not targets or self.names.get(t) in targets)
            )
            for batch in query._chunks(choices):
                selects = []
                for table in batch:
                    types = {"files": "49", "media": "3,34"}.get(action)
                    clause = f" AND (m.local_type & 65535) IN ({types})" if types else ""
                    selects.append(
                        f"SELECT {media_manifest._literal(table)} AS source_table,m.local_id,m.server_id,"
                        "m.create_time,m.local_type,m.real_sender_id,hex(m.message_content) AS message_hex,"
                        f"n.user_name AS sender_wxid FROM {query._quoted_identifier(table)} m "
                        "LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id "
                        f"WHERE m.create_time>={since} AND m.create_time<{until}{clause}"
                    )
                for raw in query._iter_query_pages(path, selects):
                    raw["_db"] = path
                    table = raw["source_table"]
                    cid = self.names.get(table, table)
                    item = query._fmt_msg(raw)
                    sender = raw.get("sender_wxid") or ""
                    code = message.normalize_type(raw["local_type"])
                    app = item.get("app", {})
                    kind = {"34": "voice", "3": "image", "1": "text", "43": "video"}.get(
                        code, app.get("kind", item["type"])
                    )
                    conv = chat_archive._id("conversation", self.account[1], cid)
                    mid = chat_archive._source_id(conv, raw)
                    row = dict(
                        id=mid,
                        conversation_id=cid,
                        conversation=contacts.resolve_contact_name(cid),
                        shard=shard,
                        local_id=str(raw["local_id"]),
                        server_id=str(raw["server_id"] or "0"),
                        timestamp=item["_ts"],
                        time=item["time"],
                        sender_id=sender,
                        sender=contacts.resolve_nickname(sender) if sender else "",
                        type=item["type"],
                        type_code=code,
                        kind=kind,
                        content=item["content"],
                        direction=item["direction"],
                    )
                    if app:
                        row["app"] = app
                        for field in ("quoted_content", "quoted_sender", "quoted_server_id"):
                            if app.get(field):
                                row[field] = app[field]
                    if app.get("file_name"):
                        row.update(filename=app["file_name"], bytes=app.get("file_size"))

                    if action == "media":
                        self.media_rows[mid] = raw
                    yield row
        self.coverage["unavailable_shards"] = sorted(
            {Path(f).name for f in self.candidates} - set(self.coverage["shards"])
        )
        self.coverage["last_file_change"] = max(
            (int(Path(f).stat().st_mtime) for f in self.candidates), default=None
        )
        if self.coverage["unavailable_shards"] and action == "sync":
            raise ValueError(
                "Sync paused. Unavailable shards: " + ", ".join(self.coverage["unavailable_shards"])
            )
        if numbers:
            self.coverage["missing_shard_numbers"] = sorted(set(range(min(10000, max(numbers)))) - numbers)
        if not self.coverage["shards"]:
            raise ValueError("No readable message shards.")

    def file_index(self, rows):
        wanted = {r["filename"].casefold() for r in rows}
        self.files = {name: [] for name in wanted}
        self.no_directory = False
        if not wanted:
            return
        try:
            for entry in received_files.iter_received_files(wanted.__contains__):
                self.files[entry[3]["name"].casefold()].append(entry)
        except FileNotFoundError:
            self.no_directory = True

    def file_info(self, row):
        md5 = row["app"].get("file_md5")
        name = row["filename"]
        if md5 and re.fullmatch("[a-fA-F0-9]{32}", md5) and md5 != "0" * 32:
            row["declared_hash"] = md5.lower()
        entries = self.files[name.casefold()]
        candidates = [e for e in entries if not row["bytes"] or e[3]["bytes"] == row["bytes"]]
        if not candidates:
            reason = "received_file_directory_missing" if self.no_directory else "received_file_not_found"
            row["cache"] = {"error": "size_mismatch" if entries else reason}
            return
        matches = []
        if row.get("declared_hash"):
            for account, path, signature, meta in candidates:
                if meta["bytes"] > 64 * 1024 * 1024:
                    continue
                try:
                    data = received_files.read_local_bytes(account, path, 64 * 1024 * 1024, signature)
                except FileNotFoundError:
                    continue
                if hashlib.md5(data, usedforsecurity=False).hexdigest() == md5.lower():
                    matches.append((meta, hashlib.sha256(data).hexdigest()))
            if matches and len({h for _, h in matches}) == 1:
                row["cache"] = dict(matches[0][0], status="verified", copies=len(matches))
                row["file_hash"] = matches[0][1]
                return
        if len(candidates) > 1:
            row["cache"] = {
                "status": "ambiguous",
                "count": len(candidates),
                "candidates": [e[3] for e in candidates[:20]],
            }
        else:
            meta = candidates[0][3]
            checked = row.get("declared_hash") and meta["bytes"] <= 64 * 1024 * 1024
            row["cache"] = dict(meta, status="content_unverified" if checked else "candidate_only")

    def media(self, row):
        raw = self.media_rows[row["id"]]
        if row["kind"] == "voice":
            import transcribe_db

            sid = row["server_id"]
            if not transcribe_db._voice_ids([sid]):
                raise ValueError("missing_server_id")
            model, reason = mcp_media._voice_ready()
            if not model:
                raise ValueError(reason)
            text = transcribe_db.transcribe_server_ids(
                [sid], model=model, bounded=True, progress=False, use_cache=False
            ).get(sid)
            return {"media_status": "ok" if text else "voice_unavailable", "transcript": text or ""}
        index = media_manifest.ImageIndex(Path(db.find_data_dir()), row["conversation_id"], [raw])
        links, reason = index.resolve(raw)
        if not links:
            raise ValueError(reason or "not_cached")
        image, _, err = mcp_media._message_image(
            index, raw, links, Path(db.get_account_files_dir()), 10 * 1024 * 1024
        )
        if not image:
            raise ValueError(err or "not_cached")
        return history_native.ocr(image["data"])


def review(start, end, topics=None, author="", mine=False):
    if not start or not end:
        raise ValueError("Specify both dates.")
    data = moments.read_moments(start=start, end=end, author=author, mine=mine, limit=None)
    if "error" in data:
        return data
    months, people, counts = {}, {}, Counter()
    for post in reversed(data["moments"]):
        month = post["published_at"][:7]
        record = months.setdefault(
            month, {"posts": 0, "topics": Counter(), "types": Counter(), "authors": Counter()}
        )
        record["posts"] += 1
        record["types"][post["type"]] += 1
        aid = post["author"]["id"]
        people[aid] = post["author"]["name"]
        record["authors"][aid] += 1
        content = " ".join(post.get(k, "") for k in ("title", "body", "description", "location")).casefold()
        for term in topics or []:
            if term.strip() and term.casefold() in content:
                record["topics"][term] += 1
                counts[term] += 1
    previous = None
    for month in sorted(months):
        entry = months[month]
        if previous:
            entry["change_since_previous_observed_month"] = entry["posts"] - previous["posts"]
            entry["topic_changes"] = {t: entry["topics"][t] - previous["topics"][t] for t in topics or []}
        previous = entry
    return {
        "coverage": data["coverage"],
        "notice": moments.NOTICE,
        "months": months,
        "people": people,
        "topics": counts,
    }


def run(**options):
    return history_core.run(Source(), **options)


if __name__ == "__main__":
    print(json.dumps(run(**json.load(sys.stdin)), ensure_ascii=False))
