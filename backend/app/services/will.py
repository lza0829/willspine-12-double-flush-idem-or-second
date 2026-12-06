from __future__ import annotations
import re
from app.db import db
from app.services.common import now, row, rows

# 再冲身份听法：首冲续命=再冲只续首冲铸下的身份；每次新铸=每次冲投新铸一个身份
VALID_REFLUSH_LISTENS = ("首冲续命", "每次新铸")


def _identity_for(delivery_id: int, flush_seq: int) -> str:
    """成功身份键：D{投递}#F{冲次}。首冲铸 F1，新铸按冲次递增，续命恒指 F1。"""
    return f"D{delivery_id}#F{flush_seq}"


def _backfill_identities(conn) -> None:
    """历史收条补身份键、投递补冲次；幂等，读写路径都可先垫一遍。"""
    rs = conn.execute("SELECT id, delivery_id, identity FROM receipts ORDER BY id").fetchall()
    maxseq: dict[int, int] = {}
    todo = []
    for r in rs:
        ident = r["identity"] or ""
        if ident:
            m = re.search(r"#F(\d+)$", ident)
            if m:
                did = r["delivery_id"]
                maxseq[did] = max(maxseq.get(did, 0), int(m.group(1)))
        else:
            todo.append(r)
    for r in todo:
        did = r["delivery_id"]
        maxseq[did] = maxseq.get(did, 0) + 1
        conn.execute(
            "UPDATE receipts SET identity=? WHERE id=?",
            (_identity_for(did, maxseq[did]), r["id"]),
        )
    conn.execute(
        """
        UPDATE deliveries
        SET flush_count = (SELECT COUNT(*) FROM receipts r WHERE r.delivery_id = deliveries.id)
        WHERE flush_count < (SELECT COUNT(*) FROM receipts r WHERE r.delivery_id = deliveries.id)
        """
    )


def _success_count(conn, device_id: int) -> int:
    """成功身份集合的唯一权威：收条栏可数的身份键（按端）。"""
    return conn.execute(
        """
        SELECT COUNT(DISTINCT r.identity) AS c
        FROM receipts r
        JOIN deliveries d ON d.id = r.delivery_id
        WHERE d.device_id=? AND r.identity <> ''
        """,
        (device_id,),
    ).fetchone()["c"]


def _pin_success_projection(conn, device_id: int) -> int:
    """互证成功投影只跟身份权威走；偏了当场钉回权威值。返回权威成功身份数。"""
    n = _success_count(conn, device_id)
    latest = conn.execute(
        "SELECT projection FROM verify_proj WHERE device_id=? AND kind='成功数' ORDER BY id DESC LIMIT 1",
        (device_id,),
    ).fetchone()
    if latest is None or latest["projection"] != str(n):
        conn.execute(
            "DELETE FROM verify_proj WHERE device_id=? AND kind='成功数'",
            (device_id,),
        )
        conn.execute(
            "INSERT INTO verify_proj(device_id, kind, projection, at) VALUES (?,?,?,?)",
            (device_id, "成功数", str(n), now()),
        )
    return n


def overview(device_id: int = 1) -> dict:
    with db() as conn:
        d = row(conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone())
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        online = conn.execute(
            "SELECT COUNT(*) AS c FROM sessions WHERE device_id=? AND state='在线'",
            (device_id,),
        ).fetchone()["c"]
        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM deliveries WHERE device_id=? AND state='待投'",
            (device_id,),
        ).fetchone()["c"]
        wills = conn.execute(
            "SELECT COUNT(*) AS c FROM wills WHERE device_id=? AND state='已附着'",
            (device_id,),
        ).fetchone()["c"]
        return {
            "端": d,
            "规钉": pol,
            "在线会话": online,
            "待投条数": pending,
            "附着遗言": wills,
        }


def list_devices() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM devices ORDER BY id").fetchall())


def list_sessions(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        if device_id is None:
            return rows(conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 60").fetchall())
        return rows(
            conn.execute(
                "SELECT * FROM sessions WHERE device_id=? ORDER BY id DESC LIMIT 60",
                (device_id,),
            ).fetchall()
        )


def open_session(device_id: int, client_id: str) -> dict:
    with db() as conn:
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒开", "说明": "规钉冻结中"}
        cur = conn.execute(
            "INSERT INTO sessions(device_id, client_id, state, attached_will_id, opened_at) VALUES (?,?,?,?,?)",
            (device_id, client_id, "在线", None, now()),
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (device_id, "开会话", f"{client_id}#{sid}", now()),
        )
        return row(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())


def list_wills(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        if device_id is None:
            return rows(conn.execute("SELECT * FROM wills ORDER BY id DESC LIMIT 60").fetchall())
        return rows(
            conn.execute(
                "SELECT * FROM wills WHERE device_id=? ORDER BY id DESC LIMIT 60",
                (device_id,),
            ).fetchall()
        )


def attach_will(session_id: int, topic: str, payload: str, qos: int = 1, retain: str = "否") -> dict:
    with db() as conn:
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒附", "说明": "规钉冻结中"}
        sess = row(conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if not sess:
            return {"结果": "无会话", "说明": f"会话{session_id}不存在"}
        if sess["state"] != "在线":
            return {"结果": "拒附", "说明": "仅在线会话可附着遗言"}
        cur = conn.execute(
            "INSERT INTO wills(device_id, session_id, topic, payload, qos, retain, state, at) VALUES (?,?,?,?,?,?,?,?)",
            (sess["device_id"], session_id, topic, payload, qos, retain, "已附着", now()),
        )
        wid = cur.lastrowid
        conn.execute("UPDATE sessions SET attached_will_id=? WHERE id=?", (wid, session_id))
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (sess["device_id"], "附着", f"会话{session_id}->遗言{wid}:{topic}", now()),
        )
        return row(conn.execute("SELECT * FROM wills WHERE id=?", (wid,)).fetchone())


def mark_offline(session_id: int, abnormal: bool = True) -> dict:
    with db() as conn:
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒断", "说明": "规钉冻结中"}
        sess = row(conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if not sess:
            return {"结果": "无会话", "说明": f"会话{session_id}不存在"}
        if sess["state"] != "在线":
            return {"结果": "已离线", "会话": sess}
        reason = "异常断开" if abnormal else "主动卸线"
        conn.execute(
            "UPDATE sessions SET state=?, closed_at=? WHERE id=?",
            ("离线", now(), session_id),
        )
        delivery = None
        if abnormal and pol.get("auto_fire") == "是" and sess.get("attached_will_id"):
            will = row(
                conn.execute("SELECT * FROM wills WHERE id=?", (sess["attached_will_id"],)).fetchone()
            )
            if will and will["state"] == "已附着":
                cur = conn.execute(
                    "INSERT INTO deliveries(will_id, session_id, device_id, topic, payload, state, reason, at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        will["id"],
                        session_id,
                        sess["device_id"],
                        will["topic"],
                        will["payload"],
                        "待投",
                        reason,
                        now(),
                    ),
                )
                did = cur.lastrowid
                conn.execute(
                    "UPDATE wills SET state=? WHERE id=?",
                    ("待投", will["id"]),
                )
                delivery = row(conn.execute("SELECT * FROM deliveries WHERE id=?", (did,)).fetchone())
        elif not abnormal and sess.get("attached_will_id"):
            conn.execute(
                "UPDATE wills SET state=? WHERE id=?",
                ("卸线作废", sess["attached_will_id"]),
            )
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (sess["device_id"], "离线", f"会话{session_id}:{reason}", now()),
        )
        sess2 = row(conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        return {"结果": "已离线", "会话": sess2, "投递": delivery, "原因": reason}


def list_deliveries(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        if device_id is None:
            return rows(conn.execute("SELECT * FROM deliveries ORDER BY id DESC LIMIT 80").fetchall())
        return rows(
            conn.execute(
                "SELECT * FROM deliveries WHERE device_id=? ORDER BY id DESC LIMIT 80",
                (device_id,),
            ).fetchall()
        )


def flush_delivery(delivery_id: int) -> dict:
    # 首冲铸下第一身份（两档听法都解释为一笔）；再冲听规钉 reflush_id_listen：
    # 首冲续命=身份键去重、集合不增；每次新铸=新铸身份键、集合加一。
    # 收条身份键、互证成功投影、事件读共用同一身份权威，同一事务落钉，未确认即整体回退。
    with db() as conn:
        _backfill_identities(conn)
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒投", "说明": "规钉冻结中"}
        d = row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone())
        if not d:
            return {"结果": "无投递", "说明": f"投递{delivery_id}不存在"}
        device_id = d["device_id"]
        if d["state"] == "待投":
            seq = (d.get("flush_count") or 0) + 1
            identity = _identity_for(delivery_id, seq)
            conn.execute(
                "UPDATE deliveries SET state=?, flush_count=? WHERE id=?",
                ("已投", seq, delivery_id),
            )
            conn.execute("UPDATE wills SET state=? WHERE id=?", ("已投", d["will_id"]))
            cur = conn.execute(
                "INSERT INTO receipts(delivery_id, code, detail, identity, at) VALUES (?,?,?,?,?)",
                (delivery_id, "OK", f"主题{d['topic']}", identity, now()),
            )
            rid = cur.lastrowid
            conn.execute(
                "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
                (device_id, "投递", f"投递{delivery_id}->收条{rid}·身份{identity}", now()),
            )
            n = _pin_success_projection(conn, device_id)
            return {
                "结果": "已投",
                "身份": identity,
                "成功身份数": n,
                "投递": row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()),
                "收条": row(conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()),
            }
        if d["state"] == "已投":
            listen = pol.get("reflush_id_listen") or ""
            if listen not in VALID_REFLUSH_LISTENS:
                return {
                    "结果": "未定听法",
                    "说明": "再冲前需先在规钉页选定再冲身份听法（首冲续命/每次新铸）",
                    "投递": d,
                }
            seq = (d.get("flush_count") or 0) + 1
            if listen == "首冲续命":
                identity = _identity_for(delivery_id, 1)
                receipt = row(
                    conn.execute(
                        "SELECT * FROM receipts WHERE delivery_id=? AND identity=? ORDER BY id LIMIT 1",
                        (delivery_id, identity),
                    ).fetchone()
                )
                conn.execute("UPDATE deliveries SET flush_count=? WHERE id=?", (seq, delivery_id))
                if not receipt:
                    # 历史撕裂缺首冲收条：按同一身份键补钉，去重后集合仍不增
                    cur = conn.execute(
                        "INSERT INTO receipts(delivery_id, code, detail, identity, at) VALUES (?,?,?,?,?)",
                        (delivery_id, "OK", f"主题{d['topic']}·续命补钉", identity, now()),
                    )
                    receipt = row(conn.execute("SELECT * FROM receipts WHERE id=?", (cur.lastrowid,)).fetchone())
                conn.execute(
                    "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
                    (device_id, "再冲", f"投递{delivery_id}再冲·听法首冲续命·身份{identity}·集合不增", now()),
                )
                n = _pin_success_projection(conn, device_id)
                return {
                    "结果": "再冲续命",
                    "听法": listen,
                    "身份": identity,
                    "成功身份数": n,
                    "说明": "首冲身份续命，成功身份集合不变",
                    "投递": row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()),
                    "收条": receipt,
                }
            identity = _identity_for(delivery_id, seq)
            conn.execute("UPDATE deliveries SET flush_count=? WHERE id=?", (seq, delivery_id))
            cur = conn.execute(
                "INSERT INTO receipts(delivery_id, code, detail, identity, at) VALUES (?,?,?,?,?)",
                (delivery_id, "OK", f"主题{d['topic']}·再冲新铸", identity, now()),
            )
            rid = cur.lastrowid
            conn.execute(
                "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
                (device_id, "再冲", f"投递{delivery_id}再冲·听法每次新铸·身份{identity}->收条{rid}·集合加一", now()),
            )
            n = _pin_success_projection(conn, device_id)
            return {
                "结果": "再冲新铸",
                "听法": listen,
                "身份": identity,
                "成功身份数": n,
                "说明": "每次冲投新铸身份，成功身份集合加一",
                "投递": row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()),
                "收条": row(conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()),
            }
        return {"结果": "不可投", "投递": d}


def void_delivery(delivery_id: int, reason: str = "作废") -> dict:
    with db() as conn:
        d = row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone())
        if not d:
            return {"结果": "无投递"}
        if d["state"] not in ("待投", "半投"):
            return {"结果": "不可作废", "投递": d}
        conn.execute(
            "UPDATE deliveries SET state=?, reason=? WHERE id=?",
            ("作废", reason, delivery_id),
        )
        conn.execute("UPDATE wills SET state=? WHERE id=?", ("作废", d["will_id"]))
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (d["device_id"], "作废投递", f"投递{delivery_id}:{reason}", now()),
        )
        return {
            "结果": "已作废",
            "投递": row(conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()),
        }


def list_receipts(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        _backfill_identities(conn)
        if device_id is None:
            return rows(
                conn.execute(
                    """
                    SELECT r.* FROM receipts r
                    JOIN deliveries d ON d.id = r.delivery_id
                    ORDER BY r.id DESC LIMIT 80
                    """
                ).fetchall()
            )
        return rows(
            conn.execute(
                """
                SELECT r.* FROM receipts r
                JOIN deliveries d ON d.id = r.delivery_id
                WHERE d.device_id=?
                ORDER BY r.id DESC LIMIT 80
                """,
                (device_id,),
            ).fetchall()
        )


def reconnect(session_id: int, new_client_id: str | None = None) -> dict:
    with db() as conn:
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒连", "说明": "规钉冻结中"}
        sess = row(conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if not sess:
            return {"结果": "无会话"}
        void_flag = pol.get("void_on_reconnect") == "是"
        pending = rows(
            conn.execute(
                "SELECT * FROM deliveries WHERE session_id=? AND state='待投'",
                (session_id,),
            ).fetchall()
        )
        actions = []
        if void_flag:
            for p in pending:
                conn.execute(
                    "UPDATE deliveries SET state=?, reason=? WHERE id=?",
                    ("作废", "重连作废", p["id"]),
                )
                conn.execute("UPDATE wills SET state=? WHERE id=?", ("作废", p["will_id"]))
                actions.append({"投递ID": p["id"], "动作": "作废"})
        else:
            for p in pending:
                actions.append({"投递ID": p["id"], "动作": "仍待投"})
        cid = new_client_id or sess["client_id"]
        cur = conn.execute(
            "INSERT INTO sessions(device_id, client_id, state, attached_will_id, opened_at) VALUES (?,?,?,?,?)",
            (sess["device_id"], cid, "在线", None, now()),
        )
        new_sid = cur.lastrowid
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (
                sess["device_id"],
                "重连",
                f"旧{session_id}->新{new_sid};void={void_flag};pending={len(pending)}",
                now(),
            ),
        )
        return {
            "结果": "已重连",
            "旧会话": session_id,
            "新会话": row(conn.execute("SELECT * FROM sessions WHERE id=?", (new_sid,)).fetchone()),
            "规钉作废": "是" if void_flag else "否",
            "待投处置": actions,
        }


def get_policy() -> dict:
    with db() as conn:
        return row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())


def set_policy(**kwargs) -> dict:
    allowed = {"ttl_sec", "auto_fire", "void_on_reconnect", "freeze", "half_occupy_listen", "reflush_id_listen", "void_scope_listen", "topic_replay_listen", "pend_gate_listen"}
    fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if "reflush_id_listen" in fields and fields["reflush_id_listen"] not in ("",) + VALID_REFLUSH_LISTENS:
        return {"结果": "拒存", "说明": "再冲身份听法仅可选 首冲续命/每次新铸"}
    if not fields:
        return get_policy()
    sets = ", ".join(f"{k}=?" for k in fields)
    with db() as conn:
        conn.execute(f"UPDATE policy SET {sets} WHERE id=1", tuple(fields.values()))
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (1, '规钉', ?, ?)",
            (str(fields), now()),
        )
        return row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())


def list_inflight(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        if device_id is None:
            return rows(conn.execute("SELECT * FROM inflight ORDER BY id DESC LIMIT 40").fetchall())
        return rows(
            conn.execute(
                """
                SELECT i.* FROM inflight i
                JOIN sessions s ON s.id = i.session_id
                WHERE s.device_id=?
                ORDER BY i.id DESC LIMIT 40
                """,
                (device_id,),
            ).fetchall()
        )


def half_start(session_id: int, kind: str = "投递") -> dict:
    # MINE_HALF_NOTE: 默认不查占用听法；同目标可叠多趟在途，且不改投递廊半截态对齐
    with db() as conn:
        pol = row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())
        if pol.get("freeze") == "是":
            return {"结果": "冻结拒半投", "说明": "规钉冻结中"}
        sess = row(conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if not sess:
            return {"结果": "无会话"}
        snap = f"ttl={pol['ttl_sec']};auto={pol['auto_fire']};void={pol['void_on_reconnect']}"
        pending = row(
            conn.execute(
                "SELECT * FROM deliveries WHERE session_id=? AND state='待投' ORDER BY id LIMIT 1",
                (session_id,),
            ).fetchone()
        )
        target = f"delivery:{pending['id']}" if pending else f"session:{session_id}"
        if pending:
            conn.execute("UPDATE deliveries SET state=? WHERE id=?", ("半投", pending["id"]))
        cur = conn.execute(
            "INSERT INTO inflight(session_id, kind, target, state, policy_snap, at) VALUES (?,?,?,?,?,?)",
            (session_id, kind, target, "进行中", snap, now()),
        )
        hid = cur.lastrowid
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (sess["device_id"], "半投起", f"inflight{hid}:{target}", now()),
        )
        return row(conn.execute("SELECT * FROM inflight WHERE id=?", (hid,)).fetchone())


def half_finish(inflight_id: int, success: bool = True) -> dict:
    with db() as conn:
        inf = row(conn.execute("SELECT * FROM inflight WHERE id=?", (inflight_id,)).fetchone())
        if not inf:
            return {"结果": "无半投"}
        if inf["state"] != "进行中":
            return {"结果": "不可收", "半投": inf}
        sess = row(conn.execute("SELECT * FROM sessions WHERE id=?", (inf["session_id"],)).fetchone())
        new_state = "完成" if success else "失败回退"
        conn.execute("UPDATE inflight SET state=? WHERE id=?", (new_state, inflight_id))
        if inf["target"].startswith("delivery:"):
            did = int(inf["target"].split(":")[1])
            if success:
                d = row(conn.execute("SELECT * FROM deliveries WHERE id=?", (did,)).fetchone())
                if d:
                    seq = (d.get("flush_count") or 0) + 1
                    identity = _identity_for(did, seq)
                    conn.execute(
                        "UPDATE deliveries SET state=?, flush_count=? WHERE id=?",
                        ("已投", seq, did),
                    )
                    conn.execute("UPDATE wills SET state=? WHERE id=?", ("已投", d["will_id"]))
                    conn.execute(
                        "INSERT INTO receipts(delivery_id, code, detail, identity, at) VALUES (?,?,?,?,?)",
                        (did, "OK", "半投收口", identity, now()),
                    )
                    _pin_success_projection(conn, d["device_id"])
            else:
                conn.execute("UPDATE deliveries SET state=? WHERE id=?", ("待投", did))
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (sess["device_id"] if sess else 1, "半投收", f"inflight{inflight_id}:{new_state}", now()),
        )
        return {
            "结果": new_state,
            "半投": row(conn.execute("SELECT * FROM inflight WHERE id=?", (inflight_id,)).fetchone()),
        }


def list_events(device_id: int | None = None) -> list[dict]:
    with db() as conn:
        if device_id is None:
            return rows(conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall())
        return rows(
            conn.execute(
                "SELECT * FROM events WHERE device_id=? ORDER BY id DESC LIMIT 100",
                (device_id,),
            ).fetchall()
        )


def get_verify(device_id: int = 1) -> dict:
    # 成功数以收条身份键为唯一权威：读到撕裂当场钉回，投影不再能撒谎
    with db() as conn:
        _backfill_identities(conn)
        success = _pin_success_projection(conn, device_id)
        proj = rows(
            conn.execute(
                "SELECT * FROM verify_proj WHERE device_id=? ORDER BY id DESC LIMIT 20",
                (device_id,),
            ).fetchall()
        )
        online = conn.execute(
            "SELECT COUNT(*) AS c FROM sessions WHERE device_id=? AND state='在线'",
            (device_id,),
        ).fetchone()["c"]
        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM deliveries WHERE device_id=? AND state IN ('待投','半投')",
            (device_id,),
        ).fetchone()["c"]
        measured = f"在线{online}/在途{pending}/收条{success}"
        return {
            "投影列表": proj,
            "实测": measured,
            "在线": online,
            "在途": pending,
            "收条数": success,
            "成功投影": success,
        }


def set_verify(device_id: int, kind: str, projection: str) -> dict:
    with db() as conn:
        _backfill_identities(conn)
        if kind == "成功数":
            # 成功数是系统钉的权威投影，手写值不采，钉回身份权威
            n = _pin_success_projection(conn, device_id)
            conn.execute(
                "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
                (device_id, "互证投影", f"成功数:钉回权威{n}(手写{projection}不采)", now()),
            )
            latest = row(
                conn.execute(
                    "SELECT * FROM verify_proj WHERE device_id=? AND kind='成功数' ORDER BY id DESC LIMIT 1",
                    (device_id,),
                ).fetchone()
            )
            return {**latest, "结果": "已钉权威", "说明": "成功数投影由收条身份权威维护，手写值不采"}
        cur = conn.execute(
            "INSERT INTO verify_proj(device_id, kind, projection, at) VALUES (?,?,?,?)",
            (device_id, kind, projection, now()),
        )
        vid = cur.lastrowid
        conn.execute(
            "INSERT INTO events(device_id, kind, detail, at) VALUES (?,?,?,?)",
            (device_id, "互证投影", f"{kind}:{projection}", now()),
        )
        return row(conn.execute("SELECT * FROM verify_proj WHERE id=?", (vid,)).fetchone())
