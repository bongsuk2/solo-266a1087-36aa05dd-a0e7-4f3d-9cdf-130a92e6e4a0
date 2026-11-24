"""退单来源归属：号段级（不逐张展开）的释放状态与来源计算。

问题
====
同一退单里可能混有“首次退款”和“撤销后重退”的票。重退号段必须指向本单
入账前**最后一次**释放这些票号的冲回流水，而不是任意一条历史撤销记录。

数据结构
========
``released_ranges`` 只保存“当前可重退”的号段及其最近一次释放来源，
行与行之间保证**互不重叠**，同来源的相邻号段合并为一行：

    (batch_no, first_ticket, last_ticket, reversal_entry_id, revoked_refund_no)

* 退单入账：把该单号段从 ``released_ranges`` 中“消费”掉（必要时拆分边界），
  票号不再可退；来源按消费前的状态计算，写入不可变的 ``refund_sources``。
* 撤销入账：把释放号段“涂”进 ``released_ranges``：覆盖/裁剪所有重叠旧行，
  写入本次冲回流水。后一次释放因此覆盖前一次，历史释放记录不会累积。
* 查询来源：只按键读取 ``refund_sources``，与历史撤销条数无关。

复杂度
======
查找与某号段相交的释放记录时，先按 ``(batch_no, first_ticket)`` 索引取
“起点不晚于查询首号”的唯一前驱行，再顺序读取起点落在查询范围内的行。
由于行间互不重叠，**不会扫描起点远在查询范围之前、互不相交的历史撤销记录**；
已被后续释放覆盖的行在写入时就被删除/裁剪，也不参与取数。单次来源确认的
取数量为 ``O(log n + k)``，``k`` 为真正与该号段相交的释放行数（不超过输出段数）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

FIRST_REFUND = "first_refund"
RE_REFUND = "re_refund"

MIGRATION_KEY = "refund_source_attribution_v1"


@dataclass(frozen=True)
class SourceSegment:
    """一个按来源切分后的票号段。"""

    first_ticket: int
    last_ticket: int
    source: str
    reversal_entry_id: int | None = None
    revoked_refund_no: str | None = None

    def as_dict(self) -> dict:
        return {
            "first_ticket": self.first_ticket,
            "last_ticket": self.last_ticket,
            "source": self.source,
            "reversal_entry_id": self.reversal_entry_id,
            "revoked_refund_no": self.revoked_refund_no,
        }


# ---------------------------------------------------------------- 区间查找

def _overlapping_rows(
    conn: sqlite3.Connection,
    batch_no: str,
    first_no: int,
    last_no: int,
) -> list[sqlite3.Row]:
    """返回与 [first_no, last_no] 相交的释放行，按首号升序。

    两步索引查询，避免扫描查询范围之前的全部历史：

    1. 前驱：``first_ticket <= first_no`` 的最后一行（可能跨过查询首号）；
    2. 后继：``first_no < first_ticket <= last_no`` 的行。

    ``released_ranges`` 行间互不重叠，故相交行只可能来自这两部分。
    """
    rows: list[sqlite3.Row] = []
    predecessor = conn.execute(
        """SELECT * FROM released_ranges
           WHERE batch_no = ? AND first_ticket <= ?
           ORDER BY first_ticket DESC
           LIMIT 1""",
        (batch_no, first_no),
    ).fetchone()
    if predecessor is not None and predecessor["last_ticket"] >= first_no:
        rows.append(predecessor)
    rows.extend(
        conn.execute(
            """SELECT * FROM released_ranges
               WHERE batch_no = ? AND first_ticket > ? AND first_ticket <= ?
               ORDER BY first_ticket""",
            (batch_no, first_no, last_no),
        ).fetchall()
    )
    return rows


# ---------------------------------------------------------------- 来源计算

def attribute_segments(
    conn: sqlite3.Connection,
    batch_no: str,
    segments: list[tuple[int, int]],
) -> list[SourceSegment]:
    """按入账前的释放状态，把一个退单的号段切分为来源段。

    未被任何释放记录覆盖的票号属于首次退款；被覆盖的票号属于重退，并带上
    最近一次释放它的冲回流水 ID 与被撤销退单号。全程只处理号段首尾。
    """
    result: list[SourceSegment] = []
    for first_no, last_no in segments:
        result.extend(_attribute_one(conn, batch_no, first_no, last_no))
    return result


def _attribute_one(
    conn: sqlite3.Connection,
    batch_no: str,
    first_no: int,
    last_no: int,
) -> list[SourceSegment]:
    pieces: list[SourceSegment] = []
    cursor = first_no
    for row in _overlapping_rows(conn, batch_no, first_no, last_no):
        piece_first = max(first_no, row["first_ticket"])
        piece_last = min(last_no, row["last_ticket"])
        if piece_first > piece_last:
            continue
        if piece_first > cursor:
            _append_piece(
                pieces, cursor, piece_first - 1, FIRST_REFUND, None, None
            )
        _append_piece(
            pieces,
            piece_first,
            piece_last,
            RE_REFUND,
            row["reversal_entry_id"],
            row["revoked_refund_no"],
        )
        cursor = piece_last + 1
    if cursor <= last_no:
        _append_piece(pieces, cursor, last_no, FIRST_REFUND, None, None)
    return pieces


def _append_piece(
    pieces: list[SourceSegment],
    first_no: int,
    last_no: int,
    source: str,
    reversal_entry_id: int | None,
    revoked_refund_no: str | None,
) -> None:
    """追加来源段；同来源且首尾相接时合并（仅发生在单个入参号段内部）。"""
    if (
        pieces
        and pieces[-1].source == source
        and pieces[-1].reversal_entry_id == reversal_entry_id
        and pieces[-1].revoked_refund_no == revoked_refund_no
        and pieces[-1].last_ticket + 1 == first_no
    ):
        pieces[-1] = SourceSegment(
            first_ticket=pieces[-1].first_ticket,
            last_ticket=last_no,
            source=source,
            reversal_entry_id=reversal_entry_id,
            revoked_refund_no=revoked_refund_no,
        )
    else:
        pieces.append(
            SourceSegment(
                first_ticket=first_no,
                last_ticket=last_no,
                source=source,
                reversal_entry_id=reversal_entry_id,
                revoked_refund_no=revoked_refund_no,
            )
        )


# ---------------------------------------------------------------- 释放状态维护

def consume_released(
    conn: sqlite3.Connection,
    batch_no: str,
    segments: list[tuple[int, int]],
) -> None:
    """退单入账：从可重退状态中移除该单号段（重叠处裁剪/删除）。"""
    for first_no, last_no in segments:
        for row in _overlapping_rows(conn, batch_no, first_no, last_no):
            row_first = row["first_ticket"]
            row_last = row["last_ticket"]
            if row_first < first_no and row_last > last_no:
                # 中间被消费：保留左右两段，来源不变。
                conn.execute(
                    "UPDATE released_ranges SET last_ticket = ? WHERE id = ?",
                    (first_no - 1, row["id"]),
                )
                conn.execute(
                    """INSERT INTO released_ranges
                       (batch_no, first_ticket, last_ticket,
                        reversal_entry_id, revoked_refund_no)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        batch_no,
                        last_no + 1,
                        row_last,
                        row["reversal_entry_id"],
                        row["revoked_refund_no"],
                    ),
                )
            elif row_first < first_no:
                conn.execute(
                    "UPDATE released_ranges SET last_ticket = ? WHERE id = ?",
                    (first_no - 1, row["id"]),
                )
            elif row_last > last_no:
                conn.execute(
                    "UPDATE released_ranges SET first_ticket = ? WHERE id = ?",
                    (last_no + 1, row["id"]),
                )
            else:
                conn.execute(
                    "DELETE FROM released_ranges WHERE id = ?", (row["id"],)
                )


def release_ranges(
    conn: sqlite3.Connection,
    batch_no: str,
    segments: list[tuple[int, int]],
    reversal_entry_id: int,
    revoked_refund_no: str,
) -> None:
    """撤销入账：用本次冲回流水覆盖旧释放状态（旧记录被裁剪或删除）。"""
    for first_no, last_no in segments:
        _paint_release(
            conn, batch_no, first_no, last_no, reversal_entry_id, revoked_refund_no
        )


def _paint_release(
    conn: sqlite3.Connection,
    batch_no: str,
    first_no: int,
    last_no: int,
    reversal_entry_id: int,
    revoked_refund_no: str,
) -> None:
    # 1) 裁剪/删除所有重叠旧行：新释放覆盖旧释放。
    for row in _overlapping_rows(conn, batch_no, first_no, last_no):
        row_first = row["first_ticket"]
        row_last = row["last_ticket"]
        if row_first < first_no and row_last > last_no:
            conn.execute(
                "UPDATE released_ranges SET last_ticket = ? WHERE id = ?",
                (first_no - 1, row["id"]),
            )
            conn.execute(
                """INSERT INTO released_ranges
                   (batch_no, first_ticket, last_ticket,
                    reversal_entry_id, revoked_refund_no)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    batch_no,
                    last_no + 1,
                    row_last,
                    row["reversal_entry_id"],
                    row["revoked_refund_no"],
                ),
            )
        elif row_first < first_no:
            conn.execute(
                "UPDATE released_ranges SET last_ticket = ? WHERE id = ?",
                (first_no - 1, row["id"]),
            )
        elif row_last > last_no:
            conn.execute(
                "UPDATE released_ranges SET first_ticket = ? WHERE id = ?",
                (last_no + 1, row["id"]),
            )
        else:
            conn.execute(
                "DELETE FROM released_ranges WHERE id = ?", (row["id"],)
            )

    # 2) 写入本次释放，再与同来源的左右相邻行合并，保持行数不随撤销次数膨胀。
    cur = conn.execute(
        """INSERT INTO released_ranges
           (batch_no, first_ticket, last_ticket,
            reversal_entry_id, revoked_refund_no)
           VALUES (?, ?, ?, ?, ?)""",
        (batch_no, first_no, last_no, reversal_entry_id, revoked_refund_no),
    )
    row_id = cur.lastrowid
    _merge_same_source_around(conn, row_id)


def _merge_same_source_around(
    conn: sqlite3.Connection, row_id: int
) -> None:
    row = conn.execute(
        "SELECT * FROM released_ranges WHERE id = ?", (row_id,)
    ).fetchone()
    if row is None:
        return
    batch_no = row["batch_no"]
    first_no = row["first_ticket"]
    last_no = row["last_ticket"]
    reversal_entry_id = row["reversal_entry_id"]
    revoked_refund_no = row["revoked_refund_no"]

    while True:
        left = conn.execute(
            """SELECT * FROM released_ranges
               WHERE batch_no = ? AND last_ticket = ?
                 AND reversal_entry_id = ? AND revoked_refund_no = ?
                 AND id <> ?
               LIMIT 1""",
            (
                batch_no,
                first_no - 1,
                reversal_entry_id,
                revoked_refund_no,
                row_id,
            ),
        ).fetchone()
        if left is None:
            break
        first_no = left["first_ticket"]
        conn.execute("DELETE FROM released_ranges WHERE id = ?", (left["id"],))
        conn.execute(
            "UPDATE released_ranges SET first_ticket = ? WHERE id = ?",
            (first_no, row_id),
        )

    while True:
        right = conn.execute(
            """SELECT * FROM released_ranges
               WHERE batch_no = ? AND first_ticket = ?
                 AND reversal_entry_id = ? AND revoked_refund_no = ?
                 AND id <> ?
               LIMIT 1""",
            (
                batch_no,
                last_no + 1,
                reversal_entry_id,
                revoked_refund_no,
                row_id,
            ),
        ).fetchone()
        if right is None:
            break
        last_no = right["last_ticket"]
        conn.execute("DELETE FROM released_ranges WHERE id = ?", (right["id"],))
        conn.execute(
            "UPDATE released_ranges SET last_ticket = ? WHERE id = ?",
            (last_no, row_id),
        )


# ---------------------------------------------------------------- 来源持久化

def insert_sources(
    conn: sqlite3.Connection,
    *,
    batch_no: str,
    order_id: int,
    refund_no: str,
    segments: list[SourceSegment],
) -> None:
    """写入不可变的来源快照；后续撤销/重退不会改写这些行。"""
    conn.executemany(
        """INSERT INTO refund_sources
           (batch_no, order_id, refund_no, first_ticket, last_ticket,
            source, reversal_entry_id, revoked_refund_no)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                batch_no,
                order_id,
                refund_no,
                seg.first_ticket,
                seg.last_ticket,
                seg.source,
                seg.reversal_entry_id,
                seg.revoked_refund_no,
            )
            for seg in segments
        ],
    )


def order_sources(
    conn: sqlite3.Connection, order_id: int
) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM refund_sources
           WHERE order_id = ?
           ORDER BY first_ticket, id""",
        (order_id,),
    ).fetchall()


# ---------------------------------------------------------------- 旧库升级

def ensure_schema(conn: sqlite3.Connection) -> None:
    """补上老库缺失的列；建表本身由 ``database.SCHEMA`` 幂等完成。"""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(refund_orders)")
    }
    if "ledger_entry_id" not in columns:
        conn.execute("ALTER TABLE refund_orders ADD COLUMN ledger_entry_id INTEGER")


def migrate(conn: sqlite3.Connection) -> None:
    """旧库升级：按账目流水顺序重建已有退单的来源，并回填冲减流水 ID。

    迁移在写事务内执行且只跑一次。重放顺序就是当初的实际入账顺序，
    因此迁移后的来源与升级前已发生的撤销/重退事实一致。
    """
    done = conn.execute(
        "SELECT 1 FROM schema_meta WHERE key = ?", (MIGRATION_KEY,)
    ).fetchone()
    if done is not None:
        return

    conn.execute("DELETE FROM refund_sources")
    conn.execute("DELETE FROM released_ranges")

    entries = conn.execute(
        "SELECT * FROM ledger_entries ORDER BY id"
    ).fetchall()
    for entry in entries:
        if entry["entry_type"] == "refund":
            _replay_refund(conn, entry)
        elif entry["entry_type"] == "reversal":
            _replay_reversal(conn, entry)

    # 兜底：老账已有冲减流水但重放时未匹配到订单的情况。
    conn.execute(
        """UPDATE refund_orders AS ro
           SET ledger_entry_id = (
               SELECT le.id FROM ledger_entries AS le
               WHERE le.batch_no = ro.batch_no
                 AND le.ref_no = ro.refund_no
                 AND le.entry_type = 'refund'
               ORDER BY le.id
               LIMIT 1
           )
           WHERE ro.ledger_entry_id IS NULL"""
    )
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, '1')",
        (MIGRATION_KEY,),
    )


def _replay_refund(conn: sqlite3.Connection, entry: sqlite3.Row) -> None:
    order = conn.execute(
        "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
        (entry["batch_no"], entry["ref_no"]),
    ).fetchone()
    if order is None:
        return
    segments = _order_segments(conn, order["id"], entry)
    attributed = attribute_segments(conn, entry["batch_no"], segments)
    insert_sources(
        conn,
        batch_no=entry["batch_no"],
        order_id=order["id"],
        refund_no=order["refund_no"],
        segments=attributed,
    )
    consume_released(conn, entry["batch_no"], segments)
    conn.execute(
        "UPDATE refund_orders SET ledger_entry_id = ? WHERE id = ?",
        (entry["id"], order["id"]),
    )


def _replay_reversal(conn: sqlite3.Connection, entry: sqlite3.Row) -> None:
    order = conn.execute(
        "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
        (entry["batch_no"], entry["ref_no"]),
    ).fetchone()
    if order is None:
        return
    segments = _order_segments(conn, order["id"], entry)
    release_ranges(
        conn,
        entry["batch_no"],
        segments,
        entry["id"],
        order["refund_no"],
    )


def _order_segments(
    conn: sqlite3.Connection, order_id: int, entry: sqlite3.Row
) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT first_ticket, last_ticket FROM refund_segments "
        "WHERE order_id = ? ORDER BY first_ticket",
        (order_id,),
    ).fetchall()
    if rows:
        return [(row["first_ticket"], row["last_ticket"]) for row in rows]
    # 极端老库若号段行缺失，退回流水明细中的号段。
    try:
        detail = json.loads(entry["detail_json"])
    except (TypeError, ValueError):
        return []
    return [
        (int(pair[0]), int(pair[1]))
        for pair in detail.get("segments", [])
        if len(pair) == 2
    ]
