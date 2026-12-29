"""Bounded reading of the selected account's local favorites metadata only."""

from pathlib import Path
import xml.etree.ElementTree as ET

import db
import history_core
import moments


def read(start, end="", keyword="", kind="", cursor="", limit=30):
    if not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    since, until = history_core.window(start, end)
    storage = Path(db.find_data_dir())
    path = moments._checked_path(storage, "favorite")
    fields = {x["name"] for x in db.query(path, "PRAGMA table_info(fav_db_item);")}
    if not {"local_id", "type", "update_time", "content"} <= fields:
        return {"error": "unsupported_favorite_schema"}
    scope = history_core.digest([str(storage), "favorites", start, end, keyword, kind])
    boundary = ""
    if cursor:
        stop, ts, lid = history_core.unpack(scope, cursor)
        if any(type(k) is not int for k in (stop, ts, lid)):
            raise ValueError("Invalid favorite cursor")
        until = min(until, stop)
        boundary = f" AND (stamp,local_id)<({ts},{lid})"
    rows = db.query(
        path,
        "SELECT local_id,type,stamp,hex(substr(content,1,524288)) AS body FROM "
        "(SELECT *, CASE WHEN update_time>20000000000 THEN update_time/1000 ELSE update_time END AS stamp "
        f"FROM fav_db_item) WHERE stamp>={since} AND stamp<{until}{boundary} ORDER BY stamp DESC,local_id DESC;",
    )
    result = []
    for row in rows:
        code = str(row["type"])
        label = {"1": "text", "2": "image", "4": "video", "5": "article", "8": "file", "18": "note"}.get(
            code, "other"
        )
        if kind and kind not in (code, label):
            continue
        ts, lid = int(row["stamp"]), int(row["local_id"])
        item = dict(id=lid, updated=ts, type=code, kind=label, fields={})
        try:
            data = bytes.fromhex(row["body"] or "")
            if b"<!DOCTYPE" in data.upper():
                raise ValueError
            root = ET.fromstring(data)
            for el in root.iter():
                tag = el.tag.lower()
                if (
                    tag
                    in {
                        "title",
                        "desc",
                        "url",
                        "sourcename",
                        "datatitle",
                        "datadesc",
                        "sourceurl",
                        "datafmt",
                        "filename",
                    }
                    and el.text
                ):
                    item["fields"].setdefault(tag, []).append(el.text[:4000])
            item["status"] = "metadata"
        except (ET.ParseError, ValueError, LookupError):
            item["status"] = "content_unavailable"
        if keyword and not any(
            keyword.casefold() in t.casefold() for group in item["fields"].values() for t in group
        ):
            continue
        result.append(item)
        if len(result) > limit:
            break
    page = result[:limit]
    more = len(result) > limit
    return {
        "favorites": page,
        "count": len(page),
        "has_more": more,
        "source": "local_metadata_only",
        "next_cursor": history_core.token(scope, [until, page[-1]["updated"], page[-1]["id"]])
        if more
        else None,
    }
