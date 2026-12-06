from __future__ import annotations
from datetime import datetime, timezone
from app.db import db, init_schema


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_if_empty() -> None:
    with db() as conn:
        init_schema(conn)
        n = conn.execute("SELECT COUNT(*) AS c FROM devices").fetchone()["c"]
        if n:
            return
        t = now()
        conn.executemany(
            "INSERT INTO devices(id, name, site, active) VALUES (?,?,?,?)",
            [
                (1, "边端甲", "仓东", "是"),
                (2, "边端乙", "仓西", "是"),
                (3, "边端丙", "仓北", "是"),
            ],
        )
        conn.execute(
            "INSERT INTO policy(id, ttl_sec, auto_fire, void_on_reconnect, freeze) VALUES (1, 300, '是', '否', '否')"
        )
        conn.execute(
            "INSERT INTO sessions(id, device_id, client_id, state, attached_will_id, opened_at) VALUES (1, 1, 'cli-jia-01', '在线', NULL, ?)",
            (t,),
        )
        conn.execute(
            "INSERT INTO sessions(id, device_id, client_id, state, attached_will_id, opened_at) VALUES (2, 2, 'cli-yi-01', '在线', NULL, ?)",
            (t,),
        )
        conn.execute(
            "INSERT INTO wills(id, device_id, session_id, topic, payload, qos, retain, state, at) VALUES (1, 1, 1, 'edge/jia/lwt', 'offline-jia', 1, '否', '已附着', ?)",
            (t,),
        )
        conn.execute("UPDATE sessions SET attached_will_id=1 WHERE id=1")
        conn.execute(
            "INSERT INTO verify_proj(id, device_id, kind, projection, at) VALUES (1, 1, '会话册', '甲在线且遗言已附着', ?)",
            (t,),
        )
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (1, '种子', '会话甲附着遗言格1', ?)",
            (t,),
        )



def ensure_mines_12() -> None:
    """MINE_12: 首冲成功已落收条、互证成功投影却被撕成 0——身份权威一开始撕裂。
    撕裂只在首张收条落钉时制造一次（夹具前提）；冷启动不再重撕，
    之后由身份权威贯通收条/互证，读到撕裂当场钉回。"""
    from app.db import db
    from app.services.common import now
    with db() as conn:
        r = conn.execute("SELECT delivery_id FROM receipts LIMIT 1").fetchone()
        if r:
            return
        d = conn.execute("SELECT id, device_id FROM deliveries ORDER BY id LIMIT 1").fetchone()
        if not d:
            return
        conn.execute(
            "INSERT INTO receipts(delivery_id, code, detail, identity, at) VALUES (?,?,?,?,?)",
            (d["id"], "OK", "mine-first", f"D{d['id']}#F1", now()),
        )
        conn.execute(
            "UPDATE deliveries SET state=?, flush_count=? WHERE id=?",
            ("已投", 1, d["id"]),
        )
        conn.execute(
            "DELETE FROM verify_proj WHERE device_id=? AND kind=?",
            (d["device_id"], "成功数"),
        )
        conn.execute(
            "INSERT INTO verify_proj(device_id, kind, projection, at) VALUES (?,?,?,?)",
            (d["device_id"], "成功数", "0", now()),
        )

    # end ensure_mines_12

# boot hook
_orig_seed_if_empty = seed_if_empty

def seed_if_empty() -> None:
    _orig_seed_if_empty()
    ensure_mines_12()
