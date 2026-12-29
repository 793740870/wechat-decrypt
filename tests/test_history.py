import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from conftest import SAMPLE_TABLE, SAMPLE_WXID, own_test_files
import favorites
import history
import query
import server


def test_search_and_quote(win_backend):
    path = next(Path(win_backend).glob("*/db_storage/message/message_0.db"))
    with sqlite3.connect(path) as conn:
        conn.execute(f"UPDATE {SAMPLE_TABLE} SET real_sender_id=1,create_time=1700000000")
        xml = "<msg><appmsg><type>57</type><title>回复</title><refermsg><svrid>1001</svrid><type>1</type><content>hello</content></refermsg></appmsg></msg>"
        conn.execute(f"INSERT INTO {SAMPLE_TABLE} VALUES(3,1003,1700000001,49,1,?)", (xml,))
    params = dict(start="2023-11-13", end="2023-11-16", conversations=[SAMPLE_WXID])
    result = json.loads(server.wechat_history(**params, sender=SAMPLE_WXID, kind="quote"))
    assert result["count"] == 1
    msg = result["messages"][0]
    assert msg["sender"] == "好友昵称"
    context = history.run(**params, action="context", message_id=msg["id"])
    assert context["quoted_original"]["content"] == "hello"
    assert history.run(**params, action="coverage")["by_kind"]["voice"] == 1


def test_recent_reports_all_and_group_sender():
    messages = [
        {"direction": "[对方]", "time": "10", "content": str(i), "is_text": True, "sender_id": "test"}
        for i in range(50)
    ]
    with patch("contacts.resolve_nickname", return_value="测试人"):
        text = query._human(
            "recent",
            dict(
                days=1,
                total=50,
                limit_reached=True,
                conversations=[dict(display="test", wxid="a@chatroom", count=50, messages=messages)],
            ),
        )
    assert text.count("[测试人]") == 50 and "上限" in text


def test_favorites(win_backend):
    directory = next(Path(win_backend).glob("*/db_storage")) / "favorite"
    directory.mkdir()
    path = directory / "favorite.db"
    with sqlite3.connect(path) as con:
        con.execute(
            "CREATE TABLE fav_db_item(local_id INTEGER, type INTEGER, update_time INTEGER, content TEXT)"
        )
        con.executemany(
            "INSERT INTO fav_db_item VALUES(?,5,1700000000,?)",
            [(1, "<favitem><title>测试</title></favitem>"), (2, "")],
        )
    own_test_files(directory, path)
    result = favorites.read("2023-11-13", limit=1)
    assert result["favorites"][0]["status"] == "content_unavailable"
    assert favorites.read("2023-11-13", cursor=result["next_cursor"])["favorites"][0]["fields"]["title"] == [
        "测试"
    ]


def test_monthly_summary():
    posts = [
        {"published_at": "2026-" + month, "author": {"id": "a", "name": "测试"}, "type": "文字", "body": "产品"}
        for month in ("02", "02", "01")
    ]
    with patch("moments.read_moments", return_value={"coverage": {}, "moments": posts}):
        result = history.review("2026-01-01", "2026-02-28", ["产品"])
    assert result["months"]["2026-02"]["topic_changes"]["产品"] == 1


def test_file_list_handles_missing_download(win_backend):
    path = next(Path(win_backend).glob("*/db_storage/message/message_0.db"))
    with sqlite3.connect(path) as conn:
        xml = "<msg><appmsg><type>6</type><title>sample.xlsx</title><appattach><fileext>xlsx</fileext></appattach></appmsg></msg>"
        conn.execute(f"INSERT INTO {SAMPLE_TABLE} VALUES(3,1003,1700000001,49,1,?)", (xml,))
    with patch("received_files.iter_received_files", side_effect=FileNotFoundError):
        page = history.run(start="2023-11-13", end="2023-11-16", action="files", extension="xlsx")
    assert page["messages"][0]["filename"] == "sample.xlsx"
    assert page["coverage"]["cache_status"] == {"received_file_directory_missing": 1}


def test_same_name_attachment_matched_by_content(tmp_path):
    import hashlib

    source = history.Source.__new__(history.Source)
    entries = [
        (tmp_path, tmp_path / name, None, {"file_id": name, "name": "sheet.xlsx", "bytes": 3})
        for name in ("one", "two")
    ]
    rows = [
        {
            "app": {"file_md5": hashlib.md5(blob, usedforsecurity=False).hexdigest()},
            "filename": "sheet.xlsx",
            "bytes": 3,
        }
        for blob in (b"aaa", b"bbb")
    ]
    with (
        patch("received_files.iter_received_files", return_value=entries) as walk,
        patch("received_files.read_local_bytes", side_effect=[b"aaa", b"bbb"] * 2),
    ):
        source.file_index(rows)
        for row in rows:
            source.file_info(row)
    assert walk.call_count == 1
    assert [row["cache"]["file_id"] for row in rows] == ["one", "two"]
