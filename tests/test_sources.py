"""退单来源查询：首次退款 / 撤销后重退、并发顺序、旧库升级与有界取数。"""

import importlib
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

BATCH = {
    "batch_no": "B1",
    "first_ticket": 1000,
    "last_ticket": 1009,
    "amount_received": 1003,
}


def _register(client, batch=BATCH):
    r = client.post("/api/batches", json=batch)
    assert r.status_code == 201, r.text
    return r.json()


def _refund(client, no, segments, batch_no="B1"):
    r = client.post(
        "/api/refunds",
        json={
            "batch_no": batch_no,
            "refund_no": no,
            "segments": [
                {"first_ticket": a, "last_ticket": b} for a, b in segments
            ],
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _reverse(client, no, batch_no="B1"):
    r = client.post(
        "/api/refunds/reverse", json={"batch_no": batch_no, "refund_no": no}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _sources(client, no, batch_no="B1"):
    r = client.get(f"/api/batches/{batch_no}/refunds/{no}/sources")
    assert r.status_code == 200, r.text
    return r.json()


def _ledger_entry_id(client, refund_no, entry_type="refund", batch_no="B1"):
    ledger = client.get(f"/api/batches/{batch_no}/ledger").json()
    matches = [
        e
        for e in ledger["entries"]
        if e["ref_no"] == refund_no and e["entry_type"] == entry_type
    ]
    assert len(matches) == 1
    return matches[0]["id"]


# ------------------------------------------------------------ 基本来源

def test_mixed_first_and_re_refund_sources(client):
    _register(client)
    _refund(client, "R1", [(1000, 1004)])  # 503
    reverse = _reverse(client, "R1")
    assert reverse["released_amount"] == 503

    _refund(client, "R2", [(1002, 1005), (1007, 1008)])  # 重退 1002..1004 + 首次 1005, 1007..1008
    body = _sources(client, "R2")

    assert body["batch_no"] == "B1"
    assert body["refund_no"] == "R2"
    assert body["status"] == "active"
    assert body["ledger_entry_id"] == _ledger_entry_id(client, "R2")
    assert body["re_refund_count"] == 1
    assert body["first_refund_count"] == 2

    re_seg = body["re_refund_segments"][0]
    assert (re_seg["first_ticket"], re_seg["last_ticket"]) == (1002, 1004)
    assert re_seg["source"] == "re_refund"
    assert re_seg["reversal_entry_id"] == _ledger_entry_id(client, "R1", "reversal")
    assert re_seg["revoked_refund_no"] == "R1"

    first_pairs = [
        (s["first_ticket"], s["last_ticket"]) for s in body["first_refund_segments"]
    ]
    assert first_pairs == [(1005, 1005), (1007, 1008)]
    for seg in body["first_refund_segments"]:
        assert seg["source"] == "first_refund"
        assert seg["reversal_entry_id"] is None
        assert seg["revoked_refund_no"] is None

    # 全量来源段按首号升序、首尾连续、覆盖原退单全部票号
    segs = body["segments"]
    assert [(s["first_ticket"], s["last_ticket"]) for s in segs] == [
        (1002, 1004),
        (1005, 1005),
        (1007, 1008),
    ]
    assert sum(s["last_ticket"] - s["first_ticket"] + 1 for s in segs) == 6


def test_all_first_refund_when_no_release(client):
    _register(client)
    _refund(client, "R1", [(1000, 1001), (1005, 1009)])
    body = _sources(client, "R1")
    assert body["re_refund_segments"] == []
    assert body["first_refund_count"] == 2
    assert [s["source"] for s in body["segments"]] == [
        "first_refund",
        "first_refund",
    ]


def test_unknown_refund_and_batch_404(client):
    _register(client)
    assert (
        client.get("/api/batches/B1/refunds/NOPE/sources").status_code == 404
    )
    assert (
        client.get("/api/batches/NOPE/refunds/R1/sources").status_code == 404
    )


# ------------------------------------------------------------ 重退指向最近一次释放

def test_re_refund_points_to_latest_release_not_old_history(client):
    _register(client)
    # 第一轮：首次退款 R1 -> 撤销，释放来源 rev1
    _refund(client, "R1", [(1000, 1004)])
    _reverse(client, "R1")
    rev1 = _ledger_entry_id(client, "R1", "reversal")
    # 第二轮：R2 重退（来源 rev1），再次撤销，释放来源 rev2
    _refund(client, "R2", [(1000, 1004)])
    # R2 的来源在撤销前后都不变
    before = _sources(client, "R2")
    _reverse(client, "R2")
    after = _sources(client, "R2")
    assert before["re_refund_segments"] == after["re_refund_segments"]
    rev2 = _ledger_entry_id(client, "R2", "reversal")
    assert rev2 != rev1

    # 第三轮：R3 重退，必须指向 rev2（本单入账前最后一次释放），而不是 rev1
    _refund(client, "R3", [(1000, 1004)])
    r3 = _sources(client, "R3")
    assert r3["re_refund_segments"][0]["reversal_entry_id"] == rev2
    assert r3["re_refund_segments"][0]["revoked_refund_no"] == "R2"


def test_partial_release_keeps_older_source_for_untouched_tickets(client):
    _register(client)
    _refund(client, "R1", [(1000, 1005)])
    _reverse(client, "R1")
    rev1 = _ledger_entry_id(client, "R1", "reversal")
    # R2 只重退 1000..1001，撤销后只有这两张改由 rev2 释放
    _refund(client, "R2", [(1000, 1001)])
    _reverse(client, "R2")
    rev2 = _ledger_entry_id(client, "R2", "reversal")

    _refund(client, "R3", [(1000, 1005)])
    segs = _sources(client, "R3")["segments"]
    assert [
        (s["first_ticket"], s["last_ticket"], s["reversal_entry_id"]) for s in segs
    ] == [
        (1000, 1001, rev2),
        (1002, 1005, rev1),
    ]


def test_late_reversal_does_not_rewrite_old_order_source(client):
    _register(client)
    _refund(client, "R1", [(1000, 1002)])
    original = _sources(client, "R1")

    _reverse(client, "R1")
    _refund(client, "R2", [(1000, 1002)])  # 重退
    _reverse(client, "R2")
    _refund(client, "R3", [(1000, 1002)])

    # R1 的来源快照（首次退款、各段首尾、冲减流水）在后续撤销/重退后保持原样；
    # 仅状态字段属于退单本身，随撤销变化。
    current = _sources(client, "R1")
    assert current["status"] == "revoked"
    for key in (
        "ledger_entry_id",
        "segments",
        "first_refund_segments",
        "re_refund_segments",
        "first_refund_count",
        "re_refund_count",
    ):
        assert current[key] == original[key]
    assert original["first_refund_segments"][0]["source"] == "first_refund"


# ------------------------------------------------------------ 失败 / 重送不产生新关系

def test_idempotent_resend_does_not_create_new_sources(client):
    _register(client)
    payload_segments = [(1000, 1002)]
    _refund(client, "R1", payload_segments)
    first = _sources(client, "R1")

    again = client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [
                {"first_ticket": a, "last_ticket": b}
                for a, b in payload_segments
            ],
        },
    )
    assert again.status_code == 201 and again.json()["idempotent"] is True
    assert _sources(client, "R1") == first
    assert first["ledger_entry_id"] == _ledger_entry_id(client, "R1")

    # 撤销重送也不产生新的释放来源：新单 R2 仍指向真正的冲回流水
    _reverse(client, "R1")
    _reverse(client, "R1")  # idempotent replay
    _refund(client, "R2", [(1000, 1002)])
    r2 = _sources(client, "R2")
    assert r2["re_refund_segments"][0]["reversal_entry_id"] == _ledger_entry_id(
        client, "R1", "reversal"
    )
    ledger = client.get("/api/batches/B1/ledger").json()
    assert len(
        [e for e in ledger["entries"] if e["entry_type"] == "reversal"]
    ) == 1


def test_failed_refund_leaves_no_source_relation(client):
    _register(client)
    _refund(client, "R1", [(1000, 1004)])
    _reverse(client, "R1")

    # 越界整单退回
    bad = client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "BAD1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1010}],
        },
    )
    assert bad.status_code == 400
    # 与未撤销退单重叠（先把 1000..1004 重新退掉）
    _refund(client, "R2", [(1000, 1004)])
    conflict = client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "BAD2",
            "segments": [{"first_ticket": 1002, "last_ticket": 1003}],
        },
    )
    assert conflict.status_code == 409

    for no in ("BAD1", "BAD2"):
        assert (
            client.get(f"/api/batches/B1/refunds/{no}/sources").status_code
            == 404
        )
    ledger = client.get("/api/batches/B1/ledger").json()
    refund_refs = [
        e["ref_no"] for e in ledger["entries"] if e["entry_type"] == "refund"
    ]
    assert refund_refs == ["R1", "R2"]


# ------------------------------------------------------------ 撤销与退票并发

def test_concurrent_reversal_and_refund_use_actual_booking_order(client):
    """并发撤销与退票：来源必须与实际入账顺序一致，失败不产生关系。"""
    import threading

    for attempt in range(15):
        batch_no = f"BC{attempt}"
        _register(
            client,
            {**BATCH, "batch_no": batch_no},
        )
        _refund(client, "R1", [(1000, 1009)], batch_no=batch_no)

        barrier = threading.Barrier(2)
        out: dict[str, int] = {}

        def reverse_worker():
            barrier.wait()
            r = client.post(
                "/api/refunds/reverse",
                json={"batch_no": batch_no, "refund_no": "R1"},
            )
            out["reverse"] = r.status_code

        def refund_worker():
            barrier.wait()
            r = client.post(
                "/api/refunds",
                json={
                    "batch_no": batch_no,
                    "refund_no": "R2",
                    "segments": [
                        {"first_ticket": 1000, "last_ticket": 1009}
                    ],
                },
            )
            out["refund"] = r.status_code

        threads = [
            threading.Thread(target=reverse_worker),
            threading.Thread(target=refund_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert out["reverse"] == 200
        ledger = client.get(f"/api/batches/{batch_no}/ledger").json()
        reversal_ids = [
            e["id"] for e in ledger["entries"] if e["entry_type"] == "reversal"
        ]
        refund_ids = [
            e["id"]
            for e in ledger["entries"]
            if e["entry_type"] == "refund" and e["ref_no"] == "R2"
        ]
        if out["refund"] == 201:
            assert len(refund_ids) == 1
            body = _sources(client, "R2", batch_no=batch_no)
            assert refund_ids[0] == body["ledger_entry_id"]
            # R1 的重叠退单只有在撤销入账后才可能成功，故必为重退
            assert body["re_refund_segments"][0]["reversal_entry_id"] == (
                reversal_ids[0]
            )
            assert body["re_refund_segments"][0]["revoked_refund_no"] == "R1"
        else:
            assert out["refund"] == 409
            assert refund_ids == []
            assert (
                client.get(
                    f"/api/batches/{batch_no}/refunds/R2/sources"
                ).status_code
                == 404
            )


# ------------------------------------------------------------ 旧库升级

OLD_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE batches (
    batch_no        TEXT PRIMARY KEY,
    first_ticket    INTEGER NOT NULL,
    last_ticket     INTEGER NOT NULL,
    ticket_count    INTEGER NOT NULL,
    amount_received INTEGER NOT NULL,
    base_share      INTEGER NOT NULL,
    extra_shares    INTEGER NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE refund_orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT NOT NULL REFERENCES batches(batch_no),
    refund_no   TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    amount      INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    revoked_at  TEXT,
    UNIQUE(batch_no, refund_no)
);

CREATE TABLE refund_segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT NOT NULL,
    order_id    INTEGER NOT NULL REFERENCES refund_orders(id),
    first_ticket INTEGER NOT NULL,
    last_ticket  INTEGER NOT NULL
);

CREATE INDEX idx_seg_batch_start
    ON refund_segments(batch_no, first_ticket, last_ticket);
CREATE INDEX idx_seg_batch_end
    ON refund_segments(batch_no, last_ticket);
CREATE INDEX idx_orders_batch ON refund_orders(batch_no);

CREATE TABLE ledger_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no     TEXT NOT NULL REFERENCES batches(batch_no),
    entry_type   TEXT NOT NULL CHECK (entry_type IN ('batch_posting', 'refund', 'reversal')),
    ref_no       TEXT NOT NULL,
    signed_amount INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    detail_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX idx_ledger_batch ON ledger_entries(batch_no, id);
"""


def _build_old_db(path):
    """旧库：R1 首次退 1000..1004 -> 撤销 -> R2 重退 1002..1006。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO batches VALUES ('B1',1000,1009,10,1003,100,3,"
            "'2024-01-01T00:00:00.000Z')"
        )
        conn.execute(
            """INSERT INTO ledger_entries
               (batch_no, entry_type, ref_no, signed_amount, balance_after,
                detail_json, created_at)
               VALUES ('B1','batch_posting','B1',1003,1003,'{}',
                       '2024-01-01T00:00:00.000Z')"""
        )
        conn.execute(
            """INSERT INTO refund_orders
               (id, batch_no, refund_no, status, amount, created_at, revoked_at)
               VALUES (1,'B1','R1','revoked',503,
                       '2024-01-01T00:00:01.000Z','2024-01-01T00:00:02.000Z')"""
        )
        conn.execute(
            """INSERT INTO refund_segments
               (batch_no, order_id, first_ticket, last_ticket)
               VALUES ('B1',1,1000,1004)"""
        )
        conn.execute(
            """INSERT INTO ledger_entries
               (batch_no, entry_type, ref_no, signed_amount, balance_after,
                detail_json, created_at)
               VALUES ('B1','refund','R1',-503,500,
                       '{"segments":[[1000,1004]],"segment_amounts":[503],"amount":503}',
                       '2024-01-01T00:00:01.000Z')"""
        )
        conn.execute(
            """INSERT INTO ledger_entries
               (batch_no, entry_type, ref_no, signed_amount, balance_after,
                detail_json, created_at)
               VALUES ('B1','reversal','R1',503,1003,
                       '{"released_amount":503,"segments":[[1000,1004]]}',
                       '2024-01-01T00:00:02.000Z')"""
        )
        conn.execute(
            """INSERT INTO refund_orders
               (id, batch_no, refund_no, status, amount, created_at, revoked_at)
               VALUES (2,'B1','R2','active',601,
                       '2024-01-01T00:00:03.000Z',NULL)"""
        )
        conn.executemany(
            """INSERT INTO refund_segments
               (batch_no, order_id, first_ticket, last_ticket)
               VALUES ('B1',2,?,?)""",
            [(1002, 1004), (1005, 1006)],
        )
        conn.execute(
            """INSERT INTO ledger_entries
               (batch_no, entry_type, ref_no, signed_amount, balance_after,
                detail_json, created_at)
               VALUES ('B1','refund','R2',-601,402,
                       '{"segments":[[1002,1004],[1005,1006]],"segment_amounts":[303,298],"amount":601}',
                       '2024-01-01T00:00:03.000Z')"""
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def upgraded_client(tmp_path, monkeypatch):
    old_path = tmp_path / "old_refunds.db"
    _build_old_db(str(old_path))
    monkeypatch.setenv("REFUND_DB_PATH", str(old_path))

    from app import database

    importlib.reload(database)
    database.init_db()  # 触发旧库升级

    from app import sources

    importlib.reload(sources)
    from app import services

    importlib.reload(services)
    from app import main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def test_old_database_upgrade_backfills_sources(upgraded_client):
    r1 = _sources(upgraded_client, "R1")
    assert r1["ledger_entry_id"] == 2
    assert r1["first_refund_segments"][0]["first_ticket"] == 1000
    assert r1["first_refund_segments"][0]["last_ticket"] == 1004

    r2 = _sources(upgraded_client, "R2")
    assert r2["ledger_entry_id"] == 4
    assert r2["re_refund_segments"] == [
        {
            "first_ticket": 1002,
            "last_ticket": 1004,
            "source": "re_refund",
            "reversal_entry_id": 3,
            "revoked_refund_no": "R1",
        }
    ]
    assert [
        (s["first_ticket"], s["last_ticket"])
        for s in r2["first_refund_segments"]
    ] == [(1005, 1006)]

    # 升级后可继续正常撤销 / 重退
    _reverse(upgraded_client, "R2")
    _refund(upgraded_client, "R3", [(1002, 1006)])
    r3 = _sources(upgraded_client, "R3")
    assert r3["re_refund_segments"][0]["reversal_entry_id"] == _ledger_entry_id(
        upgraded_client, "R2", "reversal"
    )

    # 升级只跑一次：再次 init_db 不重复回填
    from app import database

    database.init_db()
    again = _sources(upgraded_client, "R2")
    assert again["status"] == "revoked"
    for key in ("ledger_entry_id", "segments"):
        assert again[key] == r2[key]


# ------------------------------------------------------------ 有界取数

def _progress_steps(conn, fn):
    counter = {"n": 0}

    def handler():
        counter["n"] += 1
        return 0

    conn.set_progress_handler(handler, 1)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return counter["n"]


def _make_released_db(path, count):
    from app import database

    conn = database._connect(str(path))
    conn.executescript(database.SCHEMA)
    conn.execute(
        "INSERT INTO batches VALUES ('B1',1,?,?,100,0,0,"
        "'2024-01-01T00:00:00.000Z')",
        (count * 2, count * 2),
    )
    # 互不相交、来源各异（模拟“不相交的历史撤销记录”）
    conn.executemany(
        """INSERT INTO released_ranges
           (batch_no, first_ticket, last_ticket,
            reversal_entry_id, revoked_refund_no)
           VALUES ('B1',?,?,?,?)""",
        [
            (i * 2 + 1, i * 2 + 1, 1000 + i, f"RX{i}")
            for i in range(count)
        ],
    )
    conn.commit()
    return conn


def test_source_lookup_does_not_scale_with_disjoint_history(tmp_path):
    from app import sources

    def steps_for(count):
        path = tmp_path / f"perf_{count}.db"
        conn = _make_released_db(path, count)
        try:
            # 查询末尾号段：前面有 count-1 条不相交历史释放记录
            target = (count * 2 - 1, count * 2)
            steps = _progress_steps(
                conn,
                lambda: sources.attribute_segments(
                    conn, "B1", [target]
                ),
            )
            result = sources.attribute_segments(conn, "B1", [target])
            return steps, result
        finally:
            conn.close()

    small_steps, small = steps_for(50)
    large_steps, large = steps_for(5000)
    assert small[0].source == "re_refund" and large[0].source == "re_refund"
    # 100 倍的历史记录不应带来线性增长的取数工作量（B 树深度只增对数级）
    assert large_steps < small_steps * 5


def test_source_lookup_query_plan_uses_index(client):
    from app import database, sources

    _register(client)
    conn = database._connect(database.DB_PATH)
    try:
        for sql, params in [
            (
                """SELECT * FROM released_ranges
                   WHERE batch_no = ? AND first_ticket <= ?
                   ORDER BY first_ticket DESC LIMIT 1""",
                ("B1", 1005),
            ),
            (
                """SELECT * FROM released_ranges
                   WHERE batch_no = ? AND first_ticket > ? AND first_ticket <= ?
                   ORDER BY first_ticket""",
                ("B1", 1000, 1005),
            ),
        ]:
            plan = " ".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            assert "USING INDEX" in plan and "SCAN" not in plan, plan
    finally:
        conn.close()


def test_overridden_release_rows_do_not_accumulate(client):
    """同一号段反复撤销/重退：只保留当前有效释放，历史释放不堆积。"""
    from app import database

    _register(client)
    for i in range(30):
        no = f"R{i}"
        _refund(client, no, [(1000, 1004)])
        _reverse(client, no)

    conn = sqlite3.connect(database.DB_PATH)
    try:
        (rows,) = conn.execute("SELECT COUNT(*) FROM released_ranges").fetchone()
        (src_rows,) = conn.execute(
            "SELECT COUNT(*) FROM refund_sources"
        ).fetchone()
    finally:
        conn.close()
    # 30 次释放互相覆盖后只剩一个有效号段（同来源相邻段也会合并），
    # 而每次退单的来源快照仍完整保留。
    assert rows == 1
    assert src_rows == 30
