import hashlib
import json
import os
from decimal import Decimal, ROUND_HALF_UP
import mysql.connector
import time
import weakref
from mysql.connector import errorcode
from mysql.connector import pooling
import random

# configuration
MAX_LOCK_WAIT_RETRIES = 5
LOCK_WAIT_BACKOFF_MIN = 0.2
LOCK_WAIT_BACKOFF_MAX = 1

# Error codes that mean the socket/server connection died and a reconnect+retry is warranted.
# CR_SERVER_LOST_EXTENDED (2055) is the SSL BAD_LENGTH / "EOF in violation of protocol" variant a
# remote MySQL throws on a mid-statement network drop, and it is NOT covered by 2006/2013.
CONNECTION_LOST_ERRNOS = (
    errorcode.CR_SERVER_GONE_ERROR,     # 2006
    errorcode.CR_SERVER_LOST,           # 2013
    errorcode.CR_SERVER_LOST_EXTENDED,  # 2055
)


def _is_connection_lost(err):
    """True if err is a dropped-connection error the retry helpers should reconnect on.
    InterfaceError is not a DatabaseError subclass and can arrive with errno unset, so treat the
    class itself as connection-lost."""
    return isinstance(err, mysql.connector.InterfaceError) or getattr(
        err, "errno", None
    ) in CONNECTION_LOST_ERRNOS


def is_connection_lost(err):
    """Public form of the check above, for callers deciding whether a retry can help."""
    return _is_connection_lost(err)


def close_quietly(conn):
    """Close a pooled connection without letting a dead-socket reset_session() raise and mask the
    real error that sent us into a finally block."""
    try:
        conn.close()
    except Exception:
        pass

# The shared pool, set by init_connection_pool(). Defined here so get_connection's
# ``CONNECTION_POOL is None`` guard raises the intended RuntimeError (rather than a
# NameError) in credential-free generators that never initialise a pool — e.g. the
# analyzer page, where build_global_trends() catches it and just hides the bar.
CONNECTION_POOL = None


def get_connection():
    """
    Return connection from the shared pool.
    """
    if CONNECTION_POOL is None:
        raise RuntimeError(
            "Connection pool not initialized; call init_connection_pool() first."
        )
    conn = CONNECTION_POOL.get_connection()
    return conn


def get_live_connection(ping_attempts=3, ping_delay=2):
    """Check out a pooled connection and guarantee it is actually alive.

    mysql.connector's pool hands connections back without validating them, so a
    connection that the server closed while it sat idle past ``wait_timeout``
    (e.g. across a multi-hour simc run that held no DB work) comes back dead and
    the next statement raises 'MySQL Connection not available'. ``ping`` with
    ``reconnect=True`` transparently re-opens it; if even that fails we force a
    reconnect before returning. Session settings (autocommit, isolation, lock
    timeouts) are reset by a reconnect, so callers must (re)apply
    ``configure_read_session`` after checkout, which they already do per phase."""
    conn = get_connection()
    try:
        conn.ping(reconnect=True, attempts=ping_attempts, delay=ping_delay)
    except Exception:
        try:
            conn.reconnect(attempts=ping_attempts, delay=ping_delay)
        except Exception:
            # Give up on this pooled slot and return a brand-new connection so the
            # caller never receives a dead handle.
            conn = get_connection()
            conn.ping(reconnect=True, attempts=ping_attempts, delay=ping_delay)
    return conn


def init_connection_pool(host, user, password, database, port, pool_size=30, reset_session=True):
    """``reset_session=False`` skips the session reset a connection gets when it
    returns to the pool (six round trips). Only for a process whose every
    checkout calls configure_read_session and only reads: the settings then
    simply carry over to the next checkout."""
    global CONNECTION_POOL
    CONNECTION_POOL = pooling.MySQLConnectionPool(
        pool_name="region_pool",
        pool_size=pool_size,
        pool_reset_session=reset_session,
        host=host,
        user=user,
        password=password,
        database=database,
        port=port,
        autocommit=False,
        use_pure=True,
    )


def configure_read_session(conn, cursor):
    """Configure a read-only page-build session so it can never wedge the
    nightly aggregation pipeline: under the pool default autocommit=0 the
    first SELECT opens a transaction that holds a shared metadata lock on
    every table it reads until commit, which blocks the pipeline's RENAME
    swaps and queues all later queries behind them. autocommit releases the
    MDL after each statement; READ UNCOMMITTED matches the events' isolation;
    the lock timeouts bound how long a query waits instead of hanging."""
    conn.autocommit = True
    # Setting the ``autocommit`` attribute on a PooledMySQLConnection does NOT
    # reach the server (the wrapper swallows the setter), so issue it as SQL too —
    # otherwise the session stays autocommit=0 and the MDL never releases between
    # statements (and any writes on this session would roll back on pool return).
    # One statement, so a checkout costs one round trip here instead of four.
    cursor.execute(
        "SET SESSION autocommit = 1,"
        " SESSION transaction_isolation = 'READ-UNCOMMITTED',"
        " SESSION lock_wait_timeout = 120,"
        " SESSION innodb_lock_wait_timeout = 30"
    )


def commit_with_retry(connection):
    """
    Commit; on lock-wait timeout, retry commit itself (rare) same as above.
    """
    attempt = 0
    while True:
        try:
            connection.commit()
            return
        except mysql.connector.Error as err:
            if (
                err.errno == errorcode.ER_LOCK_WAIT_TIMEOUT
                and attempt < MAX_LOCK_WAIT_RETRIES
            ):
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(
                    f"Commit lock wait timeout, retrying in {wait:.2f}s (attempt {attempt + 1}/{MAX_LOCK_WAIT_RETRIES})"
                )
                connection.rollback()
                time.sleep(wait)
                attempt += 1
                continue

            if _is_connection_lost(err) and attempt < MAX_LOCK_WAIT_RETRIES:
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(f"Lost connection, reconnecting in {wait:.2f}s")
                time.sleep(wait)
                # re‑acquire a fresh connection & cursor
                connection.reconnect(attempts=5, delay=5)
                attempt += 1
                continue
            raise


# Read-ahead per cursor, {(sql, params): rows}: filled by prefetch(), answered
# from by fetch_with_retry.
_PREFETCHED = weakref.WeakKeyDictionary()
# Cursors whose fetch_with_retry calls prefetch() is collecting instead of running.
_COLLECTING = weakref.WeakKeyDictionary()


def prefetch(connection, cursor, calls):
    """Run the statements of several fetchers in one round trip.

    ``calls`` is ``[(fetch_fn, args), ...]``: fetchers about to be called as
    ``fetch_fn(connection, cursor, *args)``. Each is called dry to learn its
    statement, all statements go out as one multi-statement query, and the later
    real calls on this cursor are answered from those rows. A page build pays
    the network latency per round trip, far more than these small queries cost
    on the server.

    The list only affects speed: a call that is not listed, or whose statement
    depends on an earlier result, runs as usual. List plain row-mapping fetchers
    only, because the dry call hands them an empty result: one with a live-scan
    fallback for an empty rollup would send that scan too. Replaces the cursor's
    previous read-ahead.
    """
    statements = {}
    _COLLECTING[cursor] = statements
    try:
        for fetch_fn, args in calls:
            fetch_fn(connection, cursor, *args)
    finally:
        del _COLLECTING[cursor]
    _PREFETCHED.pop(cursor, None)
    if not statements:
        return
    keys = list(statements)
    result_sets = fetch_with_retry(
        connection, cursor,
        ";\n".join(sql.strip().rstrip(";") for sql, _ in keys),
        tuple(p for _, params in keys for p in params),
        all_sets=True,
    )
    if len(result_sets) != len(keys):
        raise RuntimeError(
            f"prefetch sent {len(keys)} statements but got {len(result_sets)} result sets"
        )
    _PREFETCHED[cursor] = dict(zip(keys, result_sets))


def prefetch_each(connection, cursor, keys, calls, group=8):
    """Yield every key, having read ahead for ``group`` keys per round trip.
    ``calls(key)`` lists the fetchers the caller runs for it (see prefetch).
    The server still runs one statement at a time, and grouping bounds the rows
    held in memory."""
    keys = list(keys)
    for i, key in enumerate(keys):
        if i % group == 0:
            prefetch(connection, cursor,
                     [call for k in keys[i:i + group] for call in calls(k)])
        yield key


def fetch_with_retry(connection, cursor, sql, params=None, all_sets=False):
    """
    Fetch data with retry logic on lock-wait timeout. ``all_sets`` returns one
    row list per statement of a multi-statement query.
    """
    collecting = _COLLECTING.get(cursor)
    if collecting is not None:
        collecting[(sql, tuple(params or ()))] = None
        return []
    ahead = _PREFETCHED.get(cursor)
    if ahead:
        rows = ahead.get((sql, tuple(params or ())))
        if rows is not None:
            # a copy per caller, as a query would give
            return [dict(r) if isinstance(r, dict) else r for r in rows]

    attempt = 0
    while True:
        try:
            cursor.execute(sql, params or ())

            rows = cursor.fetchall()
            if not all_sets:
                return rows
            result_sets = [rows]
            while cursor.nextset():
                result_sets.append(cursor.fetchall())
            return result_sets
        except mysql.connector.Error as err:
            # err.errno is the integer error code
            if (
                err.errno == errorcode.ER_LOCK_WAIT_TIMEOUT
                and attempt < MAX_LOCK_WAIT_RETRIES
            ):
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(
                    f"Lock wait timeout, rolling back and retrying in {wait:.2f}s (attempt {attempt + 1}/{MAX_LOCK_WAIT_RETRIES})"
                )
                connection.rollback()  # undo any partial work
                time.sleep(wait)
                attempt += 1
                continue
            if _is_connection_lost(err) and attempt < MAX_LOCK_WAIT_RETRIES:
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(f"Lost connection, reconnecting in {wait:.2f}s")
                time.sleep(wait)
                # re‑acquire a fresh connection & cursor
                connection.reconnect(attempts=5, delay=5)
                cursor = connection.cursor()
                # A reconnect resets session state (autocommit, isolation, lock_wait_timeout).
                # fetch_with_retry only ever serves page-build reads, so restore the read session
                # here or later SELECTs on this handle would open MDL-holding transactions and can
                # wedge the aggregation pipeline. Never do this in the write helpers below.
                try:
                    configure_read_session(connection, cursor)
                except Exception:
                    pass
                attempt += 1
                continue
            # if we hit max retried or a different error, re‑raise
            raise


def execute_with_retry(connection, cursor, sql, params=None):
    """
    Try cursor.execute(); on lock-wait timeout (1205) retry up to MAX_LOCK_WAIT_RETRIES.
    """
    attempt = 0
    while True:
        try:
            cursor.execute(sql, params or ())

            return
        except mysql.connector.Error as err:
            # err.errno is the integer error code
            if (
                err.errno == errorcode.ER_LOCK_WAIT_TIMEOUT
                and attempt < MAX_LOCK_WAIT_RETRIES
            ):
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(
                    f"Lock wait timeout, rolling back and retrying in {wait:.2f}s (attempt {attempt + 1}/{MAX_LOCK_WAIT_RETRIES})"
                )
                connection.rollback()  # undo any partial work
                time.sleep(wait)
                attempt += 1
                continue
            if _is_connection_lost(err) and attempt < MAX_LOCK_WAIT_RETRIES:
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(f"Lost connection, reconnecting in {wait:.2f}s")
                time.sleep(wait)
                # re‑acquire a fresh connection & cursor
                connection.reconnect(attempts=5, delay=5)
                cursor = connection.cursor()
                attempt += 1
                continue
            # if we hit max retried or a different error, re‑raise
            raise


def executemany_with_retry(connection, cursor, sql, param_list):
    """
    Bulk execute with retry logic.
    """
    attempt = 0
    while True:
        try:
            cursor.executemany(sql, param_list)
            return
        except mysql.connector.Error as err:
            if _is_connection_lost(err) and attempt < MAX_LOCK_WAIT_RETRIES:
                wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                    2**attempt
                )
                print(f"Lost connection, reconnecting in {wait:.2f}s")
                time.sleep(wait)
                connection.reconnect(attempts=5, delay=5)
                cursor = connection.cursor()
                attempt += 1
                continue
            raise


INSERT_RUN_SQL = "INSERT IGNORE INTO runs (`season`, `region`, `dungeon_id`, `keystone_level`, `duration`, `timestamp`, `faction`) VALUES (%s, %s, %s, %s, %s, %s, %s)"


def insert_run(
    connection,
    cursor,
    season: int,
    region: str,
    dungeon_id: str,
    keystone_level: int,
    duration: int,
    timestamp: int,
    faction: str,
):
    """Insert a run into the runs table."""
    val = (season, region, dungeon_id, keystone_level, duration, timestamp, faction)
    execute_with_retry(connection, cursor, INSERT_RUN_SQL, val)
    return cursor.lastrowid


INSERT_RUNS_SQL = "INSERT IGNORE INTO runs (`season`, `region`, `dungeon_id`, `keystone_level`, `duration`, `timestamp`, `faction`) VALUES (%s, %s, %s, %s, %s, %s, %s)"


def insert_runs_batch(connection, cursor, run_vals):
    """Bulk-insert runs, returns first inserted run_id."""
    executemany_with_retry(connection, cursor, INSERT_RUNS_SQL, run_vals)
    return cursor.lastrowid


SELECT_RUNS_SQL = "SELECT `run_id`, `dungeon_id`, `keystone_level`, `duration`, `timestamp`, `faction`, `region`, `season` FROM runs WHERE (`season`, `region`, `dungeon_id`) IN ((%s, %s, %s))"


def select_runs(connection, cursor, season, region, dungeon_id):
    param = (season, region, dungeon_id)
    execute_with_retry(connection, cursor, SELECT_RUNS_SQL, param)
    return cursor.fetchall()


INSERT_RUN_MEMBER_SQL = (
    "INSERT IGNORE INTO run_members (`run_id`, `member`) VALUES (%s, %s)"
)


def insert_run_member(connection, cursor, run_id: int, member: int):
    """Insert a member into the members table."""
    val = (run_id, member)
    return execute_with_retry(connection, cursor, INSERT_RUN_MEMBER_SQL, val)


def insert_run_members_batch(connection, cursor, rm_vals):
    """Bulk-insert run_members."""
    executemany_with_retry(connection, cursor, INSERT_RUN_MEMBER_SQL, rm_vals)


INSERT_MEMBER_SQL = "INSERT IGNORE INTO members (`spec_id`, `loadout`, `hero_talent_id`, `talent_set_id`) VALUES (%s, %s, %s, %s)"


def insert_member(
    connection,
    cursor,
    spec_id: int,
    loadout: str,
    hero_talent_id: int,
    talent_set_id: bytes = None,
):
    """Insert a member into the members table.

    ``talent_set_id`` is the BINARY(16) content hash of the member's full talent
    selection (see commonUtils.talent_set_hash), or None when the member has no
    talent rows.
    """
    val = (spec_id, loadout, hero_talent_id, talent_set_id)
    execute_with_retry(connection, cursor, INSERT_MEMBER_SQL, val)
    return cursor.lastrowid


def insert_members_batch(connection, cursor, member_vals):
    """Bulk-insert members, returns first inserted member_id.

    Each tuple is (spec_id, loadout, hero_talent_id, talent_set_id).
    """
    executemany_with_retry(connection, cursor, INSERT_MEMBER_SQL, member_vals)
    return cursor.lastrowid


INSERT_TALENT_SET_SQL = "INSERT IGNORE INTO talent_sets (`set_id`, `tree`, `talent_id`, `rank`) VALUES (%s, %s, %s, %s)"


def insert_talent_sets(connection, cursor, talent_set_rows):
    """Bulk-insert talent dictionary rows.

    Each tuple is (set_id, tree, talent_id, rank) with tree 0=class, 1=spec,
    2=hero. INSERT IGNORE keeps the dictionary de-duplicated: a set already seen
    (by any earlier member or batch) is skipped.
    """
    return executemany_with_retry(
        connection, cursor, INSERT_TALENT_SET_SQL, talent_set_rows
    )


INSERT_EQUIPMENT_SQL = "INSERT IGNORE INTO equipment (`member`, `slot`, `item_id`, `item_level`, `bonus_set_id`) VALUES (%s, %s, %s, %s, %s)"


def insert_equipment(
    connection,
    cursor,
    member: int,
    slot: str,
    item_id: int,
    item_level: int,
    bonus_set_id: bytes = None,
):
    """Insert a equipment item into the equipment table.

    ``bonus_set_id`` is the BINARY(16) content hash of the item's set of bonus
    ids (see commonUtils.bonus_set_hash), or None when the item has no bonus ids.
    """
    val = (member, slot, item_id, item_level, bonus_set_id)
    execute_with_retry(connection, cursor, INSERT_EQUIPMENT_SQL, val)
    return cursor.lastrowid


def insert_equipment_batch(connection, cursor, eq_vals):
    return executemany_with_retry(connection, cursor, INSERT_EQUIPMENT_SQL, eq_vals)


INSERT_MEMBER_CHARACTER_SQL = "INSERT IGNORE INTO member_character (member, region, blizzard_character_id, character_name, realm_slug, mplus_score, collected_ts) VALUES (%s,%s,%s,%s,%s,%s,%s)"


def insert_member_character_batch(connection, cursor, mc_vals):
    """Bulk-insert per-member character identity rows.

    Each tuple is (member, region, blizzard_character_id, character_name,
    realm_slug, mplus_score, collected_ts). character_name / realm_slug /
    mplus_score are None for simple runs (identity captured, no detailed info).
    INSERT IGNORE keeps the per-member row unique on the members PK.
    """
    return executemany_with_retry(
        connection, cursor, INSERT_MEMBER_CHARACTER_SQL, mc_vals
    )


INSERT_MEMBER_DUNGEON_SCORE_SQL = "INSERT IGNORE INTO member_dungeon_score (member, dungeon_id, rating, collected_ts) VALUES (%s,%s,%s,%s)"


def insert_member_dungeon_score_batch(connection, cursor, mds_vals):
    """Bulk-insert per-member per-dungeon M+ rating snapshots.

    Each tuple is (member, dungeon_id, rating, collected_ts). Advanced runs only
    (from the mythic-keystone-profile best_runs map_rating); simple runs write no
    rows. INSERT IGNORE keeps one row per (member, dungeon_id).
    """
    return executemany_with_retry(
        connection, cursor, INSERT_MEMBER_DUNGEON_SCORE_SQL, mds_vals
    )


INSERT_ENCHANTMENT_SQL = (
    "INSERT IGNORE INTO enchantments (`equipment_id`, `enchantment_id`) VALUES (%s, %s)"
)


def insert_enchantments(connection, cursor, enchantments):
    """Insert a enchantment into the enchantments table."""
    executemany_with_retry(connection, cursor, INSERT_ENCHANTMENT_SQL, enchantments)
    return cursor.lastrowid


INSERT_SOCKET_SQL = "INSERT IGNORE INTO sockets (`equipment_id`, `socket_type`, `socket_item_id`) VALUES (%s, %s, %s)"


def insert_sockets(connection, cursor, sockets):
    """Insert a socket into the sockets table."""
    try:
        # try the fast path
        executemany_with_retry(connection, cursor, INSERT_SOCKET_SQL, sockets)
        return cursor.lastrowid
    except mysql.connector.errors.DatabaseError as err:
        # catch the 1467 “Failed to read auto-increment” bug and fall back
        if err.errno == 1467:
            lastid = None
            for sock in sockets:
                # single-row insert never trips the bug
                execute_with_retry(connection, cursor, INSERT_SOCKET_SQL, sock)
                lastid = cursor.lastrowid
            return lastid
        # anything else, re-raise
        raise


INSERT_BONUS_SET_SQL = (
    "INSERT IGNORE INTO bonus_sets (`set_id`, `bonus_id`) VALUES (%s, %s)"
)


def insert_bonus_sets(connection, cursor, bonus_set_rows):
    """Bulk-insert bonus dictionary rows.

    Each tuple is (set_id, bonus_id). INSERT IGNORE keeps the dictionary
    de-duplicated: a set already seen (by any earlier item or batch) is skipped.
    """
    return executemany_with_retry(
        connection, cursor, INSERT_BONUS_SET_SQL, bonus_set_rows
    )


INSERT_STATS_SQL = "INSERT INTO Mythistone.character_stats (`member`, stat, raw, percent) VALUES(%s, %s, %s, %s);"


def insert_stats(
    connection, cursor, member: int, stat: str, raw: float, percent: float
):
    """Insert a stat into the character_stats table."""
    val = (member, stat, raw, percent)
    execute_with_retry(connection, cursor, INSERT_STATS_SQL, val)
    return cursor.lastrowid


def insert_stats_batch(connection, cursor, eq_vals):
    return executemany_with_retry(connection, cursor, INSERT_STATS_SQL, eq_vals)


# ---------------------------------------------------------------------------
# Atomic run-batch write (collector). A run, its members and all of their gear
# commit together or not at all: a run row without members can never be repaired
# later, because INSERT IGNORE then reports the run as a duplicate.
# ---------------------------------------------------------------------------

TXN_RETRY_ERRNOS = (errorcode.ER_LOCK_WAIT_TIMEOUT, errorcode.ER_LOCK_DEADLOCK)


def run_in_transaction(connection, work):
    """Run ``work(cursor)`` as ONE transaction and return its result.

    The per-statement helpers above answer a lock wait timeout by rolling back
    and retrying that single statement, which inside a larger unit would commit
    everything after the retry and silently drop everything before it. Here a
    lock wait timeout, a deadlock or a dropped connection rolls back and re-runs
    the whole unit, so ``work`` must be safe to call again from scratch.
    """
    attempt = 0
    while True:
        cursor = None
        try:
            cursor = connection.cursor()
            result = work(cursor)
            connection.commit()
            return result
        except mysql.connector.Error as err:
            lost = _is_connection_lost(err)
            if not lost:
                connection.rollback()
            retryable = lost or getattr(err, "errno", None) in TXN_RETRY_ERRNOS
            if not retryable or attempt >= MAX_LOCK_WAIT_RETRIES:
                raise
            wait = random.uniform(LOCK_WAIT_BACKOFF_MIN, LOCK_WAIT_BACKOFF_MAX) * (
                2**attempt
            )
            print(
                f"Transaction failed ({err}), re-running it in {wait:.2f}s "
                f"(attempt {attempt + 1}/{MAX_LOCK_WAIT_RETRIES})"
            )
            time.sleep(wait)
            if lost:
                connection.reconnect(attempts=5, delay=5)
            attempt += 1
        except BaseException:
            try:
                connection.rollback()
            except Exception:
                pass
            raise
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass


# No IGNORE on the two id-bearing inserts below: their ids are derived from the
# first id of each multi-row statement, so a row that IGNORE silently skipped
# would shift every later id onto the wrong parent. A bad row has to raise.
INSERT_MEMBER_STRICT_SQL = "INSERT INTO members (`spec_id`, `loadout`, `hero_talent_id`, `talent_set_id`) VALUES (%s, %s, %s, %s)"
INSERT_EQUIPMENT_STRICT_SQL = "INSERT INTO equipment (`member`, `slot`, `item_id`, `item_level`, `bonus_set_id`) VALUES (%s, %s, %s, %s, %s)"
# IGNORE here so one odd stat value costs that stat row, not the whole run.
INSERT_STATS_IGNORE_SQL = "INSERT IGNORE INTO character_stats (`member`, stat, raw, percent) VALUES (%s, %s, %s, %s)"

# Rows per multi-row INSERT. One equipment batch is a few thousand short rows,
# far below max_allowed_packet at this size.
WRITE_CHUNK_ROWS = 1000


def _insert_rows(cursor, sql, rows):
    for start in range(0, len(rows), WRITE_CHUNK_ROWS):
        cursor.executemany(sql, rows[start : start + WRITE_CHUNK_ROWS])


def _insert_rows_returning_ids(cursor, sql, rows):
    """Multi-row insert into an AUTO_INCREMENT table; returns one id per row.

    A multi-row INSERT with a known row count gets consecutive ids in every
    innodb_autoinc_lock_mode, and lastrowid is the first of them.
    """
    ids = []
    for start in range(0, len(rows), WRITE_CHUNK_ROWS):
        chunk = rows[start : start + WRITE_CHUNK_ROWS]
        cursor.executemany(sql, chunk)
        if cursor.rowcount != len(chunk) or not cursor.lastrowid:
            raise RuntimeError(
                f"expected {len(chunk)} inserted rows, got {cursor.rowcount}; "
                "cannot map generated ids"
            )
        ids.extend(range(cursor.lastrowid, cursor.lastrowid + len(chunk)))
    return ids


def _insert_socket_rows(cursor, rows):
    try:
        _insert_rows(cursor, INSERT_SOCKET_SQL, rows)
    except mysql.connector.errors.DatabaseError as err:
        # same 1467 "Failed to read auto-increment" fallback as insert_sockets
        if err.errno != 1467:
            raise
        for row in rows:
            cursor.execute(INSERT_SOCKET_SQL, row)


def insert_run_batch(cursor, runs):
    """Insert a batch of runs with everything that hangs off them. Does NOT
    commit: call it through run_in_transaction.

    Each run is ``{"run": (season, region, dungeon_id, keystone_level, duration,
    timestamp, faction), "members": [...]}``. A member is either
    ``{"member_id": id}`` (link an existing member row to this run) or a new
    member::

        {"row": (spec_id, loadout, hero_talent_id, talent_set_id),
         "talent_rows": [(set_id, tree, talent_id, rank), ...],
         "character": (region, blizzard_character_id, character_name,
                       realm_slug, mplus_score),
         "dungeon_scores": [(dungeon_id, rating), ...],
         "stats": [(stat, raw, percent), ...],
         "equipment": [{"row": (slot, item_id, item_level, bonus_set_id),
                        "bonus_rows": [(set_id, bonus_id), ...],
                        "enchantments": [enchantment_id, ...],
                        "sockets": [(socket_type, socket_item_id), ...]}]}

    Returns ``(run_ids, member_ids)``, both aligned with ``runs``: ``run_ids[i]``
    is None when the run already existed (nothing else is written for it), and
    ``member_ids[i]`` lists that run's member ids in member order.
    """
    run_ids = []
    for run in runs:
        cursor.execute(INSERT_RUN_SQL, run["run"])
        # lastrowid == 0 means INSERT IGNORE skipped a duplicate
        run_ids.append(cursor.lastrowid or None)
    member_ids = [[] for _ in runs]
    new_runs = [(i, run) for i, run in enumerate(runs) if run_ids[i]]
    if not new_runs:
        return run_ids, member_ids

    fresh = [m for _, run in new_runs for m in run["members"] if "member_id" not in m]

    # Dictionary rows first. Hitting an existing set makes this transaction hold
    # a shared lock on it until commit, so the nightly orphan sweep cannot delete
    # a set this batch is about to reference. Sorted into primary-key order, the
    # order the sweep scans in: any other order can deadlock with it.
    talent_sets = {}
    bonus_sets = {}
    for m in fresh:
        if m["talent_rows"]:
            talent_sets.setdefault(m["talent_rows"][0][0], m["talent_rows"])
        for eq in m["equipment"]:
            if eq["bonus_rows"]:
                bonus_sets.setdefault(eq["bonus_rows"][0][0], eq["bonus_rows"])
    _insert_rows(
        cursor, INSERT_TALENT_SET_SQL, sorted(r for rows in talent_sets.values() for r in rows)
    )
    _insert_rows(
        cursor, INSERT_BONUS_SET_SQL, sorted(r for rows in bonus_sets.values() for r in rows)
    )

    fresh_ids = _insert_rows_returning_ids(
        cursor, INSERT_MEMBER_STRICT_SQL, [m["row"] for m in fresh]
    )
    next_fresh = iter(fresh_ids)

    run_member_rows = []
    character_rows = []
    score_rows = []
    stat_rows = []
    equipment_rows = []
    equipment_children = []
    for i, run in new_runs:
        collected_ts = run["run"][5]
        for m in run["members"]:
            if "member_id" in m:
                mid = m["member_id"]
            else:
                mid = next(next_fresh)
                character_rows.append((mid, *m["character"], collected_ts))
                score_rows.extend(
                    (mid, did, rating, collected_ts) for did, rating in m["dungeon_scores"]
                )
                stat_rows.extend((mid, *stat) for stat in m["stats"])
                for eq in m["equipment"]:
                    equipment_rows.append((mid, *eq["row"]))
                    equipment_children.append(eq)
            member_ids[i].append(mid)
            run_member_rows.append((run_ids[i], mid))

    _insert_rows(cursor, INSERT_RUN_MEMBER_SQL, run_member_rows)
    equipment_ids = _insert_rows_returning_ids(
        cursor, INSERT_EQUIPMENT_STRICT_SQL, equipment_rows
    )
    enchant_rows = []
    socket_rows = []
    for eq_id, eq in zip(equipment_ids, equipment_children):
        enchant_rows.extend((eq_id, ench) for ench in eq["enchantments"])
        socket_rows.extend((eq_id, stype, sid) for stype, sid in eq["sockets"])
    _insert_rows(cursor, INSERT_ENCHANTMENT_SQL, enchant_rows)
    _insert_socket_rows(cursor, socket_rows)
    _insert_rows(cursor, INSERT_STATS_IGNORE_SQL, stat_rows)
    _insert_rows(cursor, INSERT_MEMBER_CHARACTER_SQL, character_rows)
    _insert_rows(cursor, INSERT_MEMBER_DUNGEON_SCORE_SQL, score_rows)
    return run_ids, member_ids


INSERT_DUNGEON_SQL = (
    "INSERT INTO dungeon_data "
    "(dungeon_id, slug, name_en_us, upgrade_1_duration, upgrade_2_duration, upgrade_3_duration) "
    "VALUES (%s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE "
    "slug = VALUES(slug), name_en_us = VALUES(name_en_us), "
    "upgrade_1_duration = VALUES(upgrade_1_duration), "
    "upgrade_2_duration = VALUES(upgrade_2_duration), "
    "upgrade_3_duration = VALUES(upgrade_3_duration)"
)


def insert_dungeon_data(
    connection,
    cursor,
    dungeon_id: str,
    slug: str,
    name_en_us: str,
    up1: int,
    up2: int,
    up3: int,
):
    params = (dungeon_id, slug, name_en_us, up1, up2, up3)
    execute_with_retry(connection, cursor, INSERT_DUNGEON_SQL, params)


def commit_changes(connection):
    """Commit changes to the database."""
    try:
        commit_with_retry(connection)
    except mysql.connector.Error as err:
        print(f"Error committing changes: {err}")


# fetching data

FETCH_SLOTS_SQL = "SELECT slot, slot_group FROM Mythistone.slot_group_map;"


def fetch_slots(connection, cursor):
    """Fetch slot information from the database."""
    return fetch_with_retry(connection, cursor, FETCH_SLOTS_SQL)


FETCH_TOP_ITEM_BY_SLOT_SQL = """
SELECT
  item_id,
  SUM(run_count) AS equip_count
FROM Mythistone.global_aggregated_equipment
WHERE spec_id = %s
  AND season  = %s
  AND slot    = %s
GROUP BY item_id
ORDER BY equip_count DESC, item_id
LIMIT 10;
"""


def fetch_top_items_for_slot(connection, cursor, spec_id, season, slot):
    """Fetch the top items from the database."""
    params = (spec_id, season, slot)
    return fetch_with_retry(connection, cursor, FETCH_TOP_ITEM_BY_SLOT_SQL, params)


FETCH_TOP_ITEM_BY_SLOT_GROUP_SQL = """
SELECT
  item_id,
  SUM(run_count) AS equip_count
FROM Mythistone.global_aggregated_equipment
JOIN Mythistone.slot_group_map sgm ON sgm.slot = Mythistone.global_aggregated_equipment.slot
WHERE spec_id = %s
  AND season  = %s
  AND slot_group = %s
GROUP BY item_id
ORDER BY equip_count DESC, item_id
LIMIT 10;
"""


def fetch_top_items_for_slot_group(connection, cursor, spec_id, season, slot_group):
    """Fetch the top items from the database."""
    params = (spec_id, season, slot_group)
    return fetch_with_retry(
        connection, cursor, FETCH_TOP_ITEM_BY_SLOT_GROUP_SQL, params
    )


FETCH_TOP_ITEMS_BY_SLOT_WITH_BONUS_SQL = """
-- SQL: top items with top bonus per item (MySQL 8+)
WITH top_items AS (
  SELECT
    ae.item_id,
    SUM(ae.run_count) AS equip_count,
    MAX(P.item_id IS NOT NULL) AS is_priority
  FROM Mythistone.global_aggregated_equipment ae
  LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
  WHERE ae.spec_id = %s
    AND ae.season  = %s
    AND ae.slot    = %s
  GROUP BY ae.item_id
  ORDER BY is_priority DESC, equip_count DESC, ae.item_id
  LIMIT 10
),
bonus_sums AS (
  SELECT
    item_id,
    bonus_list,
    SUM(run_count) AS list_count
  FROM Mythistone.global_aggregated_bonus_lists
  WHERE spec_id = %s
    AND season  = %s
    AND item_id IN (SELECT item_id FROM top_items)
  GROUP BY item_id, bonus_list
),
ranked AS (
  SELECT
    item_id,
    bonus_list,
    list_count,
    ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY list_count DESC, bonus_list) AS rn
  FROM bonus_sums
)
SELECT
  ti.item_id,
  ti.equip_count,
  r.bonus_list,
  r.list_count,
  gai.max_timed_key,
  gai.max_depleted_key,
  ti.is_priority
FROM top_items ti
LEFT JOIN (
  SELECT item_id, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
  FROM Mythistone.global_aggregated_items
  WHERE spec_id = %s AND season = %s
  GROUP BY item_id
) gai ON gai.item_id = ti.item_id
LEFT JOIN ranked r ON ti.item_id = r.item_id AND r.rn = 1
ORDER BY ti.is_priority DESC, ti.equip_count DESC, ti.item_id;
"""


# Same query as above but against the per-hero-tree twins, filtered to one hero
# tree (see the hero-grained global_aggregated_* tables).
FETCH_TOP_ITEMS_BY_SLOT_WITH_BONUS_BY_HERO_SQL = """
WITH top_items AS (
  SELECT ae.item_id, SUM(ae.run_count) AS equip_count, MAX(P.item_id IS NOT NULL) AS is_priority
  FROM Mythistone.global_aggregated_equipment ae
  LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
  WHERE ae.spec_id = %s AND ae.season = %s AND ae.slot = %s AND ae.hero_talent_id = %s
  GROUP BY ae.item_id
  ORDER BY is_priority DESC, equip_count DESC, ae.item_id
  LIMIT 10
),
bonus_sums AS (
  SELECT item_id, bonus_list, SUM(run_count) AS list_count
  FROM Mythistone.global_aggregated_bonus_lists
  WHERE spec_id = %s AND season = %s AND hero_talent_id = %s
    AND item_id IN (SELECT item_id FROM top_items)
  GROUP BY item_id, bonus_list
),
ranked AS (
  SELECT item_id, bonus_list, list_count,
         ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY list_count DESC, bonus_list) AS rn
  FROM bonus_sums
)
SELECT ti.item_id, ti.equip_count, r.bonus_list, r.list_count,
       gai.max_timed_key, gai.max_depleted_key, ti.is_priority
FROM top_items ti
LEFT JOIN Mythistone.global_aggregated_items gai
  ON gai.item_id = ti.item_id AND gai.spec_id = %s AND gai.season = %s AND gai.hero_talent_id = %s
LEFT JOIN ranked r ON ti.item_id = r.item_id AND r.rn = 1
ORDER BY ti.is_priority DESC, ti.equip_count DESC, ti.item_id;
"""


def fetch_top_items_for_slot_with_bonus(
    connection, cursor, spec_id, season, slot, hero_talent_id=None, *, pin_priority
):
    """Fetch the top items with bonus for a specific slot from the database.

    When ``hero_talent_id`` is given, reads the per-hero-tree twin tables so the
    result covers only that hero tree. ``pin_priority``
    (commonUtils.season_priority_active) ranks priority_item_ids first.
    """
    if hero_talent_id is None:
        sql = FETCH_TOP_ITEMS_BY_SLOT_WITH_BONUS_SQL
        params = (pin_priority, spec_id, season, slot, spec_id, season, spec_id, season)
    else:
        sql = FETCH_TOP_ITEMS_BY_SLOT_WITH_BONUS_BY_HERO_SQL
        params = (
            pin_priority, spec_id, season, slot, hero_talent_id,
            spec_id, season, hero_talent_id,
            spec_id, season, hero_talent_id,
        )
    rows = fetch_with_retry(connection, cursor, sql, params)

    data = []
    for row in rows:
        # row = (item_id, equip_count, bonus_list, list_count, max_timed_key, max_depleted_key, is_priority)
        item_id = row[0]
        equip_count = row[1]
        bonus_list = row[2]  # may be None
        list_count = row[3]  # may be None
        max_timed_key = row[4]
        max_depleted_key = row[5]
        data.append(
            {
                "item": item_id,
                "count": int(equip_count),
                "max_timed_key": int(max_timed_key) if max_timed_key else 0,
                "max_depleted_key": int(max_depleted_key) if max_depleted_key else 0,
                "bonus": {"ids": bonus_list, "count": int(list_count)}
                if bonus_list is not None
                else None,
                "priority": bool(row[6]),
            }
        )
    return data


FETCH_TOP_ITEMS_BY_SLOT_GROUP_WITH_BONUS_SQL = """
-- SQL: top items (slot_group) with top bonus per item (MySQL 8+)
WITH top_items AS (
  SELECT
    ae.item_id,
    SUM(ae.run_count) AS equip_count,
    MAX(P.item_id IS NOT NULL) AS is_priority
  FROM Mythistone.global_aggregated_equipment ae
  JOIN Mythistone.slot_group_map sgm ON sgm.slot = ae.slot
  LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
  WHERE ae.spec_id = %s
    AND ae.season  = %s
    AND sgm.slot_group = %s
  GROUP BY ae.item_id
  ORDER BY is_priority DESC, equip_count DESC, ae.item_id
  LIMIT 10
),
bonus_sums AS (
  SELECT
    item_id,
    bonus_list,
    SUM(run_count) AS list_count
  FROM Mythistone.global_aggregated_bonus_lists
  WHERE spec_id = %s
    AND season  = %s
    AND item_id IN (SELECT item_id FROM top_items)
  GROUP BY item_id, bonus_list
),
ranked AS (
  SELECT
    item_id,
    bonus_list,
    list_count,
    ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY list_count DESC, bonus_list) AS rn
  FROM bonus_sums
)
SELECT
  ti.item_id,
  ti.equip_count,
  r.bonus_list,
  r.list_count,
  gai.max_timed_key,
  gai.max_depleted_key,
  ti.is_priority
FROM top_items ti
LEFT JOIN (
  SELECT item_id, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
  FROM Mythistone.global_aggregated_items
  WHERE spec_id = %s AND season = %s
  GROUP BY item_id
) gai ON gai.item_id = ti.item_id
LEFT JOIN ranked r ON ti.item_id = r.item_id AND r.rn = 1
ORDER BY ti.is_priority DESC, ti.equip_count DESC, ti.item_id;
"""


FETCH_TOP_ITEMS_BY_SLOT_GROUP_WITH_BONUS_BY_HERO_SQL = """
WITH top_items AS (
  SELECT ae.item_id, SUM(ae.run_count) AS equip_count, MAX(P.item_id IS NOT NULL) AS is_priority
  FROM Mythistone.global_aggregated_equipment ae
  JOIN Mythistone.slot_group_map sgm ON sgm.slot = ae.slot
  LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
  WHERE ae.spec_id = %s AND ae.season = %s AND sgm.slot_group = %s AND ae.hero_talent_id = %s
  GROUP BY ae.item_id
  ORDER BY is_priority DESC, equip_count DESC, ae.item_id
  LIMIT 10
),
bonus_sums AS (
  SELECT item_id, bonus_list, SUM(run_count) AS list_count
  FROM Mythistone.global_aggregated_bonus_lists
  WHERE spec_id = %s AND season = %s AND hero_talent_id = %s
    AND item_id IN (SELECT item_id FROM top_items)
  GROUP BY item_id, bonus_list
),
ranked AS (
  SELECT item_id, bonus_list, list_count,
         ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY list_count DESC, bonus_list) AS rn
  FROM bonus_sums
)
SELECT ti.item_id, ti.equip_count, r.bonus_list, r.list_count,
       gai.max_timed_key, gai.max_depleted_key, ti.is_priority
FROM top_items ti
LEFT JOIN Mythistone.global_aggregated_items gai
  ON gai.item_id = ti.item_id AND gai.spec_id = %s AND gai.season = %s AND gai.hero_talent_id = %s
LEFT JOIN ranked r ON ti.item_id = r.item_id AND r.rn = 1
ORDER BY ti.is_priority DESC, ti.equip_count DESC, ti.item_id;
"""


def fetch_top_items_for_slot_group_with_bonus(
    connection, cursor, spec_id, season, slot_group, hero_talent_id=None, *, pin_priority
):
    """Fetch top items for a slot_group along with each item's top bonus_list (MySQL 8+).
    ``pin_priority`` as in fetch_top_items_for_slot_with_bonus."""
    if hero_talent_id is None:
        sql = FETCH_TOP_ITEMS_BY_SLOT_GROUP_WITH_BONUS_SQL
        # param order must match the SQL: pin, spec, season, slot_group, spec, season, spec, season
        params = (pin_priority, spec_id, season, slot_group, spec_id, season, spec_id, season)
    else:
        sql = FETCH_TOP_ITEMS_BY_SLOT_GROUP_WITH_BONUS_BY_HERO_SQL
        params = (
            pin_priority, spec_id, season, slot_group, hero_talent_id,
            spec_id, season, hero_talent_id,
            spec_id, season, hero_talent_id,
        )
    rows = fetch_with_retry(connection, cursor, sql, params)

    data = []
    for row in rows:
        # row = (item_id, equip_count, bonus_list, list_count, max_timed_key, max_depleted_key, is_priority)
        item_id = row[0]
        equip_count = row[1]
        bonus_list = row[2]  # may be None
        list_count = row[3]  # may be None
        max_timed_key = row[4]
        max_depleted_key = row[5]
        data.append(
            {
                "item": item_id,
                "count": int(equip_count),
                "max_timed_key": int(max_timed_key) if max_timed_key else 0,
                "max_depleted_key": int(max_depleted_key) if max_depleted_key else 0,
                "bonus": {"ids": bonus_list, "count": int(list_count)}
                if bonus_list is not None
                else None,
                "priority": bool(row[6]),
            }
        )
    return data


# Per-slot totals (runs with any item in the slot) for one spec — the
# denominators for the spec page's gear-list noise filter
# (generateSpecPages.filter_gear_entries).
FETCH_SLOT_TOTALS_SQL = """
SELECT slot, SUM(run_count)
  FROM Mythistone.global_aggregated_equipment
 WHERE spec_id = %s
   AND season  = %s
 GROUP BY slot;
"""


FETCH_SLOT_TOTALS_BY_HERO_SQL = """
SELECT slot, SUM(run_count)
  FROM Mythistone.global_aggregated_equipment
 WHERE spec_id = %s
   AND season  = %s
   AND hero_talent_id = %s
 GROUP BY slot;
"""


def fetch_slot_totals(connection, cursor, spec_id, season, hero_talent_id=None):
    """Total runs per slot (any item equipped) for one spec, as {slot: runs}."""
    if hero_talent_id is None:
        rows = fetch_with_retry(connection, cursor, FETCH_SLOT_TOTALS_SQL, (spec_id, season))
    else:
        rows = fetch_with_retry(
            connection, cursor, FETCH_SLOT_TOTALS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
        )
    return {r[0]: int(r[1]) for r in rows}


# Cheap "is this season ready for simc BiS" probe. gather_candidates ultimately
# reads global_aggregated_equipment; if the season has no rows there yet (the
# pre-season gap, before any new-season runs are collected and aggregated) then
# every spec would fail with "no candidate items". The simc collector uses this
# to skip the per-spec loop and emit a single "no data yet" alert instead of one
# failure alert per spec. LIMIT 1 keeps it O(1).
SIMC_SEASON_HAS_GEAR_DATA_SQL = """
SELECT 1
  FROM Mythistone.global_aggregated_equipment
 WHERE season = %s
 LIMIT 1;
"""


def simc_season_has_gear_data(connection, cursor, season):
    """True if any aggregated gear data exists for the season (i.e. the season is
    ready for BiS simulation). Reads under the same relaxed isolation the rest of
    the simc reads use (configure_read_session on the connection)."""
    rows = fetch_with_retry(connection, cursor, SIMC_SEASON_HAS_GEAR_DATA_SQL, (season,))
    return bool(rows)


# Every item id that appears in some spec page's top-10 gear list, computed in
# one sweep. Must stay in lockstep with the top_items CTEs of
# FETCH_TOP_ITEMS_BY_SLOT[_GROUP]_WITH_BONUS_SQL above: same table, same
# grouping (per slot and per slot_group), same top-10 cutoff, the same
# priority-first order with its deterministic item_id tiebreak, and pinned
# priority items always kept — generateItemPages uses this to guarantee a
# page exists for every item the spec pages link. Crucially it is restricted
# to the spec ids and slots/slot groups the spec pages actually render:
# without that, sparse partitions the pages never show (SHIRT/TABARD rows,
# unknown spec ids, per-slot FINGER_1/TRINKET_1 instead of the grouped lists)
# each "protect" up to 10 junk items apiece.
FETCH_SPEC_PAGE_LINKED_ITEMS_SQL = """
WITH slot_sums AS (
  SELECT ae.spec_id, ae.slot, ae.item_id, SUM(ae.run_count) AS equip_count,
         MAX(P.item_id IS NOT NULL) AS is_priority
    FROM Mythistone.global_aggregated_equipment ae
    LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
   WHERE ae.season = %s
     AND ae.spec_id IN ({spec_ph})
     AND ae.slot IN ({slot_ph})
   GROUP BY ae.spec_id, ae.slot, ae.item_id
),
slot_ranked AS (
  SELECT item_id,
         equip_count,
         is_priority,
         ROW_NUMBER() OVER (PARTITION BY spec_id, slot
                            ORDER BY is_priority DESC, equip_count DESC, item_id) AS rn,
         SUM(equip_count) OVER (PARTITION BY spec_id, slot) AS slot_total
    FROM slot_sums
),
group_sums AS (
  SELECT ae.spec_id, sgm.slot_group, ae.item_id, SUM(ae.run_count) AS equip_count,
         MAX(P.item_id IS NOT NULL) AS is_priority
    FROM Mythistone.global_aggregated_equipment ae
    JOIN Mythistone.slot_group_map sgm ON sgm.slot = ae.slot
    LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
   WHERE ae.season = %s
     AND ae.spec_id IN ({spec_ph})
     AND sgm.slot_group IN ({group_ph})
   GROUP BY ae.spec_id, sgm.slot_group, ae.item_id
),
group_ranked AS (
  SELECT item_id,
         equip_count,
         is_priority,
         ROW_NUMBER() OVER (PARTITION BY spec_id, slot_group
                            ORDER BY is_priority DESC, equip_count DESC, item_id) AS rn,
         SUM(equip_count) OVER (PARTITION BY spec_id, slot_group) AS slot_total
    FROM group_sums
),
weapon_sums AS (
  SELECT ae.spec_id, ae.slot, ae.item_id, SUM(ae.run_count) AS equip_count,
         MAX(P.item_id IS NOT NULL) AS is_priority
    FROM Mythistone.global_aggregated_equipment ae
    LEFT JOIN Mythistone.priority_item_ids P ON P.item_id = ae.item_id AND %s
   WHERE ae.season = %s
     AND ae.spec_id IN ({spec_ph})
     AND ae.slot IN ({weapon_ph})
   GROUP BY ae.spec_id, ae.slot, ae.item_id
),
weapon_ranked AS (
  SELECT item_id,
         equip_count,
         is_priority,
         ROW_NUMBER() OVER (PARTITION BY spec_id, slot
                            ORDER BY is_priority DESC, equip_count DESC, item_id) AS rn,
         ROW_NUMBER() OVER (PARTITION BY spec_id
                            ORDER BY is_priority DESC, equip_count DESC, item_id, slot) AS rn_comb,
         SUM(equip_count) OVER (PARTITION BY spec_id) AS weapon_total
    FROM weapon_sums
)
SELECT item_id FROM slot_ranked
 WHERE rn <= 10 AND (rn <= %s OR equip_count >= slot_total * %s OR is_priority)
UNION
SELECT item_id FROM group_ranked
 WHERE rn <= 10 AND (rn <= %s OR equip_count >= slot_total * %s OR is_priority)
UNION
SELECT item_id FROM weapon_ranked
 WHERE rn <= 10 AND (rn_comb <= %s OR equip_count >= weapon_total * %s OR is_priority);
"""


def fetch_spec_page_linked_items(connection, cursor, season, spec_ids, slots,
                                 slot_groups, weapon_slots, min_keep, min_share_pct, *, pin_priority):
    """Item ids linked from any spec page's per-slot top-10 gear lists, after
    the gear-list noise filter.

    ``spec_ids`` are the specs that actually get a page, ``slots`` the
    individually-rendered armor slot names, ``slot_groups`` the grouped ones
    (FINGER/TRINKET) and ``weapon_slots`` MAIN_HAND/OFF_HAND — weapons keep
    per-slot top-10 lists but share one denominator and one min-keep floor
    across both slots (generateSpecPages.filter_weapon_gear_entries), so a
    two-hander spec's stray off-hand loadouts never surface. ``min_keep`` /
    ``min_share_pct`` are generateSpecPages.GEAR_LIST_MIN_KEEP /
    GEAR_LIST_MIN_SLOT_SHARE: past the floor a list entry must hold
    ``min_share_pct``% of its denominator. With ``pin_priority`` priority items
    (priority_item_ids) rank first and always pass the filter. Returns a set of str item ids."""
    if not (spec_ids and slots and slot_groups and weapon_slots):
        raise ValueError("spec_ids, slots, slot_groups and weapon_slots must all be non-empty")
    sql = FETCH_SPEC_PAGE_LINKED_ITEMS_SQL.format(
        spec_ph=", ".join(["%s"] * len(spec_ids)),
        slot_ph=", ".join(["%s"] * len(slots)),
        group_ph=", ".join(["%s"] * len(slot_groups)),
        weapon_ph=", ".join(["%s"] * len(weapon_slots)),
    )
    share = float(min_share_pct) / 100.0
    params = (
        (pin_priority, season) + tuple(spec_ids) + tuple(slots)
        + (pin_priority, season) + tuple(spec_ids) + tuple(slot_groups)
        + (pin_priority, season) + tuple(spec_ids) + tuple(weapon_slots)
        + (min_keep, share, min_keep, share, min_keep, share)
    )
    rows = fetch_with_retry(connection, cursor, sql, params)
    return {str(r[0]) for r in rows}


FETCH_TOP_ENCHANT_FOR_SLOT_SQL = """
SELECT
    enchantment_id,
    SUM(run_count) AS equip_count,
    MAX(max_timed_key) AS max_timed_key,
    MAX(max_depleted_key) AS max_depleted_key
  FROM Mythistone.global_aggregated_enchantments_slot_group
  WHERE spec_id = %s
    AND season  = %s
    AND slot_group = %s
  GROUP BY enchantment_id
  ORDER BY equip_count DESC
  LIMIT %s
"""


FETCH_TOP_ENCHANT_FOR_SLOT_BY_HERO_SQL = """
SELECT
    enchantment_id,
    run_count AS equip_count,
    max_timed_key,
    max_depleted_key
  FROM Mythistone.global_aggregated_enchantments_slot_group
  WHERE spec_id = %s
    AND season  = %s
    AND slot_group = %s
    AND hero_talent_id = %s
  ORDER BY equip_count DESC
  LIMIT %s
"""


def fetch_top_enchant_for_slot(connection, cursor, spec_id, season, slot_group, amount, hero_talent_id=None):
    """Fetch the top enchant for a specific slot from the database."""
    if hero_talent_id is None:
        params = (spec_id, season, slot_group, amount)
        return fetch_with_retry(connection, cursor, FETCH_TOP_ENCHANT_FOR_SLOT_SQL, params)
    params = (spec_id, season, slot_group, hero_talent_id, amount)
    return fetch_with_retry(connection, cursor, FETCH_TOP_ENCHANT_FOR_SLOT_BY_HERO_SQL, params)


FETCH_WEAPON_TEMP_ENCHANT_USAGE_SQL = """
SELECT enchantment_id, SUM(run_count) AS equip_count
  FROM Mythistone.global_aggregated_enchantments_slot_group
  WHERE spec_id = %s
    AND season = %s
    AND slot_group = 'WEAPON'
    AND enchantment_id IN ({ids})
  GROUP BY enchantment_id
  ORDER BY equip_count DESC
"""

FETCH_WEAPON_TEMP_ENCHANT_USAGE_BY_HERO_SQL = """
SELECT enchantment_id, SUM(run_count) AS equip_count
  FROM Mythistone.global_aggregated_enchantments_slot_group
  WHERE spec_id = %s
    AND season = %s
    AND slot_group = 'WEAPON'
    AND hero_talent_id = %s
    AND enchantment_id IN ({ids})
  GROUP BY enchantment_id
  ORDER BY equip_count DESC
"""


def fetch_weapon_temp_enchant_usage(connection, cursor, spec_id, season, effect_ids, hero_talent_id=None):
    """Per-enchantment_id WEAPON-slot run counts for the given temp-enchant effectIds.

    Returns ``[(enchantment_id, run_count), ...]``. Empty list when ``effect_ids`` is
    empty (no oils to look up)."""
    ids = [int(e) for e in (effect_ids or [])]
    if not ids:
        return []
    id_ph = ", ".join(["%s"] * len(ids))
    if hero_talent_id is None:
        sql = FETCH_WEAPON_TEMP_ENCHANT_USAGE_SQL.format(ids=id_ph)
        params = (spec_id, season, *ids)
    else:
        sql = FETCH_WEAPON_TEMP_ENCHANT_USAGE_BY_HERO_SQL.format(ids=id_ph)
        params = (spec_id, season, hero_talent_id, *ids)
    return fetch_with_retry(connection, cursor, sql, params)


FETCH_TOP_SOCKET_FOR_ITEM_SQL = """
SELECT ais.socket_item_id, SUM(ais.run_count) AS equip_count, MAX(ais.max_timed_key) AS max_timed_key, MAX(ais.max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_item_sockets AS ais
WHERE ais.spec_id = %s
  AND ais.season  = %s
  AND ais.item_id = %s
GROUP BY ais.socket_item_id
ORDER BY equip_count DESC
LIMIT 10;

"""


def fetch_top_sockets_for_item(connection, cursor, spec_id, season, item_id):
    """Fetch the top sockets for a specific item from the database."""
    params = (spec_id, season, item_id)
    return fetch_with_retry(connection, cursor, FETCH_TOP_SOCKET_FOR_ITEM_SQL, params)


FETCH_TOP_SOCKETS_FOR_ITEMS_SQL = """
SELECT ais.item_id, ais.socket_item_id, SUM(ais.run_count) AS equip_count, MAX(ais.max_timed_key) AS max_timed_key, MAX(ais.max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_item_sockets AS ais
WHERE ais.spec_id = %s
  AND ais.season  = %s
  AND ais.item_id IN ({placeholders})
GROUP BY ais.item_id, ais.socket_item_id
ORDER BY ais.item_id, equip_count DESC;
"""


FETCH_TOP_SOCKETS_FOR_ITEMS_BY_HERO_SQL = """
SELECT ais.item_id, ais.socket_item_id, SUM(ais.run_count) AS equip_count, MAX(ais.max_timed_key) AS max_timed_key, MAX(ais.max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_item_sockets AS ais
WHERE ais.spec_id = %s
  AND ais.season  = %s
  AND ais.hero_talent_id = %s
  AND ais.item_id IN ({placeholders})
GROUP BY ais.item_id, ais.socket_item_id
ORDER BY ais.item_id, equip_count DESC;
"""


def fetch_top_sockets_for_items(connection, cursor, spec_id, season, item_ids, hero_talent_id=None):
    """
    Return dict: { str(item_id): [ (socket_item_id, equip_count), ... ], ... }
    Runs one query for all item_ids.
    """
    if not item_ids:
        return {}
    # ensure items are strings/ints, and build placeholders
    item_ids_clean = [str(i) for i in item_ids]
    placeholders = ",".join(["%s"] * len(item_ids_clean))
    if hero_talent_id is None:
        sql = FETCH_TOP_SOCKETS_FOR_ITEMS_SQL.format(placeholders=placeholders)
        params = [spec_id, season] + item_ids_clean
    else:
        sql = FETCH_TOP_SOCKETS_FOR_ITEMS_BY_HERO_SQL.format(placeholders=placeholders)
        params = [spec_id, season, hero_talent_id] + item_ids_clean
    rows = fetch_with_retry(connection, cursor, sql, params)
    out = {}
    for row in rows:
        item_id, socket_item_id, equip_count, max_timed_key, max_depleted_key = row
        key = str(item_id)
        out.setdefault(key, []).append((socket_item_id, int(equip_count), max_timed_key, max_depleted_key))
    return out


FETCH_TOP_BONUS_IDS_FOR_ITEM_SQL = """
SELECT
  bonus_list,
  SUM(run_count) AS list_count
FROM Mythistone.global_aggregated_bonus_lists
WHERE spec_id = %s
  AND season  = %s
  AND item_id = %s
GROUP BY bonus_list
ORDER BY list_count DESC, bonus_list
LIMIT 1;

"""


def fetch_top_bonus_ids_for_item(connection, cursor, spec_id, season, item_id):
    """Fetch the top bonus IDs for a specific item from the database."""
    params = (spec_id, season, item_id)
    return fetch_with_retry(
        connection, cursor, FETCH_TOP_BONUS_IDS_FOR_ITEM_SQL, params
    )


FETCH_TOP_SOCKETS_SQL = """
SELECT ais.socket_item_id, SUM(ais.run_count) AS equip_count, MAX(ais.max_timed_key) AS max_timed_key, MAX(ais.max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_item_sockets AS ais
WHERE ais.spec_id = %s
  AND ais.season  = %s
GROUP BY ais.socket_item_id
ORDER BY equip_count DESC
LIMIT 10;
"""


FETCH_TOP_SOCKETS_BY_HERO_SQL = """
SELECT ais.socket_item_id, SUM(ais.run_count) AS equip_count, MAX(ais.max_timed_key) AS max_timed_key, MAX(ais.max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_item_sockets AS ais
WHERE ais.spec_id = %s
  AND ais.season  = %s
  AND ais.hero_talent_id = %s
GROUP BY ais.socket_item_id
ORDER BY equip_count DESC
LIMIT 10;
"""


def fetch_top_sockets(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the top sockets for a specific item from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_TOP_SOCKETS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_TOP_SOCKETS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


# ---------------------------------------------------------------------------
# Item-page sweeps
#
# The dedicated item pages (generateItemPages.py) need data keyed by item_id
# rather than by spec/slot. Each helper sweeps one spec at a time: every one of
# these aggregation tables has a primary key that *starts* with spec_id, so
# filtering by spec_id (plus season) uses the index, whereas a season-only
# filter would force a full table scan (the bonus table in particular is huge
# and carries a large text column). The generator loops over the specs and
# buckets rows by item_id (keeping the per-spec split for the bySpec view).
# ---------------------------------------------------------------------------

FETCH_ITEM_SPEC_USAGE_SQL = """
SELECT item_id, SUM(run_count) AS run_count, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_items
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id
HAVING run_count > 0;
"""


def fetch_item_spec_usage(connection, cursor, season, spec_id):
    """Per-item usage rollup for one spec/season.

    Returns rows: (item_id, run_count, max_timed_key, max_depleted_key).
    Across all specs, the distinct item_ids here define which items get a page.
    """
    return fetch_with_retry(
        connection, cursor, FETCH_ITEM_SPEC_USAGE_SQL, (spec_id, season)
    )


FETCH_ITEM_SOCKET_USAGE_SQL = """
SELECT item_id, socket_item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_item_sockets
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id, socket_item_id;
"""


def fetch_item_socket_usage(connection, cursor, season, spec_id):
    """Per-(item, gem) socket usage for one spec/season.

    Returns rows: (item_id, socket_item_id, run_count).
    """
    return fetch_with_retry(
        connection, cursor, FETCH_ITEM_SOCKET_USAGE_SQL, (spec_id, season)
    )


FETCH_ITEM_BONUS_USAGE_SQL = """
SELECT item_id, bonus_list, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_bonus_lists
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id, bonus_list
HAVING run_count > 0;
"""


def fetch_item_bonus_usage(connection, cursor, season, spec_id):
    """Per-(item, bonus_list) usage for one spec/season (ilvl / bonus variants).

    Returns rows: (item_id, bonus_list, run_count). The generator keeps only the
    top few combos per item.
    """
    return fetch_with_retry(
        connection, cursor, FETCH_ITEM_BONUS_USAGE_SQL, (spec_id, season)
    )


FETCH_ITEM_DUNGEON_USAGE_SQL = """
SELECT item_id, dungeon_id, keystone_level,
       SUM(CASE WHEN upgrade_tier = 'depleted' THEN 0 ELSE run_count END) AS timed_runs,
       SUM(CASE WHEN upgrade_tier = 'depleted' THEN run_count ELSE 0 END) AS depleted_runs
FROM Mythistone.aggregated_equipment
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id, dungeon_id, keystone_level;
"""


def fetch_item_dungeon_usage(connection, cursor, season, spec_id):
    """Per-(item, dungeon, keystone level) usage for one spec, split timed/depleted.

    Collapses hero_talent / tier / slot out of aggregated_equipment. Returns rows:
    (item_id, dungeon_id, keystone_level, timed_runs, depleted_runs).
    """
    return fetch_with_retry(
        connection, cursor, FETCH_ITEM_DUNGEON_USAGE_SQL, (spec_id, season)
    )


# --- "best in slot" signals for the item page ------------------------------

FETCH_SIMC_BIS_RANK1_SQL = """
SELECT i.spec_id, i.item_id, i.dps_pct_gain
FROM Mythistone.simc_bis_items i
JOIN Mythistone.simc_bis_meta m ON m.spec_id = i.spec_id AND m.season = i.season
WHERE i.season = %s AND i.`rank` = 1 AND m.inputs_at >= %s;
"""


def fetch_simc_bis_rank1(connection, cursor, season, fresh_since):
    """SimulationCraft rank-1 (BiS) pick per spec+slot for the season, limited
    to runs whose gear snapshot is at or after `fresh_since`
    (commonUtils.simc_fresh_cutoff).

    Returns rows: (spec_id, item_id, dps_pct_gain). Used to mark which specs an
    item is the simulated best-in-slot for.
    """
    return fetch_with_retry(connection, cursor, FETCH_SIMC_BIS_RANK1_SQL, (season, fresh_since))


FETCH_TOP50_ITEM_COUNTS_SQL = """
SELECT spec_id, item_id, COUNT(DISTINCT `rank`, map_challenge_mode_id) AS cnt
FROM Mythistone.top_player_loadout_items
WHERE season = %s
GROUP BY spec_id, item_id;
"""

FETCH_TOP50_LOADOUT_TOTALS_SQL = """
SELECT spec_id, COUNT(*) AS total
FROM Mythistone.top_player_loadouts
WHERE season = %s
GROUP BY spec_id;
"""


def fetch_top50_item_counts(connection, cursor, season):
    """How many top-player loadouts equip each (spec, item).

    Returns rows: (spec_id, item_id, cnt) where cnt is distinct loadouts.
    """
    return fetch_with_retry(connection, cursor, FETCH_TOP50_ITEM_COUNTS_SQL, (season,))


def fetch_top50_loadout_totals(connection, cursor, season):
    """Total top-player loadouts per spec: {str(spec_id): total}."""
    rows = fetch_with_retry(connection, cursor, FETCH_TOP50_LOADOUT_TOTALS_SQL, (season,))
    return {str(sp): int(t) for sp, t in rows}


FETCH_ENCHANT_SLOTGROUP_USAGE_SQL = """
SELECT spec_id, slot_group, enchantment_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_enchantments_slot_group
WHERE season = %s
GROUP BY spec_id, slot_group, enchantment_id;
"""


def fetch_enchant_slotgroup_usage(connection, cursor, season):
    """Enchant usage per (spec, slot_group).

    Returns rows: (spec_id, slot_group, enchantment_id, run_count). The generator
    picks the most-used enchant per slot group (per spec and globally).
    """
    return fetch_with_retry(connection, cursor, FETCH_ENCHANT_SLOTGROUP_USAGE_SQL, (season,))


FETCH_TOP_LOADOUT_SQL = """
WITH summed AS (
  SELECT
    spec_id,
    season,
    hero_talent_id,
    loadout,
    run_count AS total_runs,
    max_timed_key,
    max_depleted_key
  FROM Mythistone.global_aggregated_loadout_data
  WHERE spec_id = %s   
    AND season  = %s   
)
, ranked AS (
  SELECT
    *,
    ROW_NUMBER() OVER (PARTITION BY hero_talent_id ORDER BY total_runs DESC, loadout) AS rn
  FROM summed
)
SELECT hero_talent_id, loadout, total_runs, max_timed_key, max_depleted_key
FROM ranked
WHERE rn = 1
ORDER BY hero_talent_id;


"""


def fetch_top_loadout(connection, cursor, spec_id, season):
    """Fetch the top loadout for a specific spec and season from the database."""
    params = (spec_id, season)
    return fetch_with_retry(connection, cursor, FETCH_TOP_LOADOUT_SQL, params)


# Same idea per dungeon: `global_aggregated_loadout_data` is season-wide, so the
# per-dungeon variant reads the dungeon-keyed aggregation and sums the run
# counts over keystone level / upgrade tier. A loadout string is one complete
# build, so counting whole strings stays exact even though the per-talent
# aggregations are sampled.
FETCH_TOP_LOADOUT_PER_DUNGEON_SQL = """
WITH summed AS (
  SELECT
    dungeon_id,
    hero_talent_id_key AS hero_talent_id,
    loadout,
    SUM(run_count) AS total_runs
  FROM Mythistone.aggregated_loadout_data
  WHERE spec_id = %s
    AND season  = %s
    AND loadout IS NOT NULL
  GROUP BY dungeon_id, hero_talent_id_key, loadout
)
, ranked AS (
  SELECT
    *,
    ROW_NUMBER() OVER (
      PARTITION BY dungeon_id, hero_talent_id
      ORDER BY total_runs DESC, loadout
    ) AS rn
  FROM summed
)
SELECT dungeon_id, hero_talent_id, loadout, total_runs
FROM ranked
WHERE rn = 1
ORDER BY dungeon_id, hero_talent_id;
"""


def fetch_top_loadout_per_dungeon(connection, cursor, spec_id, season):
    """Most-run talent loadout string per (dungeon, hero tree) for a spec."""
    params = (spec_id, season)
    return fetch_with_retry(
        connection, cursor, FETCH_TOP_LOADOUT_PER_DUNGEON_SQL, params
    )


FETCH_LOADOUT_KEY_LEVELS_SQL = """
SELECT
  hero_talent_id_key AS hero_talent_id,
  loadout,
  keystone_level,
  upgrade_tier <> 'depleted' AS timed,
  SUM(run_count) AS runs
FROM Mythistone.aggregated_loadout_data
WHERE spec_id = %s
  AND season  = %s
  AND loadout IS NOT NULL
GROUP BY hero_talent_id_key, loadout, keystone_level, timed;
"""


def fetch_loadout_key_levels(connection, cursor, spec_id, season):
    """Runs per (hero tree, loadout string, key level, timed) for a spec: the
    input of the talent build paths (talentBuilds.build_hero_tree_builds)."""
    return fetch_with_retry(
        connection, cursor, FETCH_LOADOUT_KEY_LEVELS_SQL, (spec_id, season)
    )


FETCH_HERO_TREE_OVERVIEW_SQL = """
SELECT
  hero_talent_id,
  run_count AS total_runs,
  max_timed_key,
  max_depleted_key
FROM Mythistone.global_aggregated_hero_talent_overview
WHERE spec_id = %s
  AND hero_talent_id IS NOT NULL
  AND hero_talent_id <> 0
ORDER BY run_count DESC;
"""

def fetch_hero_tree_overview(connection, cursor, spec_id):
    """Fetch the top hero trees for a specific spec from the database."""
    params = (spec_id,)
    return fetch_with_retry(connection, cursor, FETCH_HERO_TREE_OVERVIEW_SQL, params)


FETCH_HERO_TREE_DIFFERENCES_SQL = """
SELECT hero_talent_id, dungeon_id, SUM(run_count), AVG(avg_rank) 
FROM Mythistone.aggregated_hero_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s  
GROUP BY aht.hero_talent_id, aht.dungeon_id 
"""


def fetch_hero_tree_differences(connection, cursor, spec_id, season):
    """Fetch the hero talents differences for a specific spec and season from the database."""
    params = (spec_id, season)
    return fetch_with_retry(connection, cursor, FETCH_HERO_TREE_DIFFERENCES_SQL, params)


FETCH_HERO_TALENTS_DIFFERENCES_SQL = """
SELECT hero_talent_id, dungeon_id, talent_id, SUM(run_count), AVG(avg_rank) 
FROM Mythistone.aggregated_hero_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s  
GROUP BY aht.talent_id, aht.hero_talent_id, aht.dungeon_id 
"""


def fetch_hero_talents_differences(connection, cursor, spec_id, season):
    """Fetch the hero talents differences for a specific spec and season from the database."""
    params = (spec_id, season)
    return fetch_with_retry(
        connection, cursor, FETCH_HERO_TALENTS_DIFFERENCES_SQL, params
    )


FETCH_SPEC_TALENTS_DIFFERENCES_SQL = """
SELECT hero_talent_id, dungeon_id, talent_id, SUM(run_count), AVG(avg_rank) 
FROM Mythistone.aggregated_spec_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s  
GROUP BY aht.talent_id, aht.hero_talent_id, aht.dungeon_id 
"""


def fetch_spec_talents_differences(connection, cursor, spec_id, season):
    """Fetch the spec talents differences for a specific spec and season from the database."""
    params = (spec_id, season)
    return fetch_with_retry(
        connection, cursor, FETCH_SPEC_TALENTS_DIFFERENCES_SQL, params
    )


FETCH_CLASS_TALENTS_DIFFERENCES_SQL = """
SELECT hero_talent_id, dungeon_id, talent_id, SUM(run_count), AVG(avg_rank) 
FROM Mythistone.aggregated_class_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s  
GROUP BY aht.talent_id, aht.hero_talent_id, aht.dungeon_id 
"""


def fetch_class_talents_differences(connection, cursor, spec_id, season):
    """Fetch the class talents differences for a specific spec and season from the database."""
    params = (spec_id, season)
    return fetch_with_retry(
        connection, cursor, FETCH_CLASS_TALENTS_DIFFERENCES_SQL, params
    )


FETCH_HERO_TALENTS_TOTAL_AMOUNT_SQL = """
SELECT COUNT(DISTINCT talent_id) AS distinct_talents
FROM Mythistone.aggregated_hero_talent
WHERE spec_id = %s
  AND season = %s;
"""


def fetch_hero_talent_total_amount(connection, cursor, spec_id, season):
    """Fetch the different amount of talents that we have data for"""
    params = (spec_id, season)
    return fetch_with_retry(
        connection, cursor, FETCH_HERO_TALENTS_TOTAL_AMOUNT_SQL, params
    )


FETCH_SPEC_DATA_COUNT_SQL = """
SELECT SUM(run_count) AS total_runs
FROM aggregated_spec
WHERE spec_id = %s
  AND hero_talent_id <> 0;

"""


def fetch_spec_data_count(connection, cursor, spec_id):
    """Fetch the spec data count for a specific spec from the database.
    Always returns an int (0 if no runs)."""
    params = (spec_id,)
    result = fetch_with_retry(connection, cursor, FETCH_SPEC_DATA_COUNT_SQL, params)

    if isinstance(result, dict):
        rows = next(iter(result.values()), [])
    else:
        rows = result or []

    if not rows:
        return 1

    first = rows[0]

    if isinstance(first, dict):
        val = first.get("total_runs")
    elif isinstance(first, (list, tuple)):
        val = first[0] if len(first) > 0 else None
    else:
        try:
            val = int(first)
        except Exception:
            return 1

    return int(val) if val is not None else 1


INSERT_EMBELLISHMENT_SQL = """
INSERT IGNORE INTO embellishments (`bonus_id`, `item_id`) VALUES (%s, %s)
"""

def insert_embellishment(connection, cursor, bonus_id, item_id):
    """Insert a new embellishment into the database."""
    params = (bonus_id, item_id)
    return execute_with_retry(connection, cursor, INSERT_EMBELLISHMENT_SQL, params)

INSERT_CRAFTED_ITEM_ID_SQL = """
  INSERT IGNORE INTO crafted_item_ids (`item_id`) VALUES (%s)
"""

def insert_crafted_item_id(connection, cursor, item_id):
    params = (item_id,)
    return execute_with_retry(connection, cursor, INSERT_CRAFTED_ITEM_ID_SQL, params)


INSERT_TIER_SET_ITEM_SQL = """
  INSERT IGNORE INTO tier_set_items (`item_id`, `item_set_id`) VALUES (%s, %s)
"""

def insert_tier_set_item(connection, cursor, item_id, item_set_id):
    """Insert a new tier set item into the database."""
    params = (item_id, item_set_id)
    return execute_with_retry(connection, cursor, INSERT_TIER_SET_ITEM_SQL, params)


DELETE_OUTDATED_SPARK_BONUS_IDS_SQL = "DELETE FROM Mythistone.outdated_spark_bonus_ids"
INSERT_OUTDATED_SPARK_BONUS_ID_SQL = """
  INSERT INTO Mythistone.outdated_spark_bonus_ids (`bonus_id`) VALUES (%s)
"""

def replace_outdated_spark_bonus_ids(connection, cursor, bonus_ids):
    """Replace the old-season spark bonus ids (the set flips every season). The caller commits."""
    execute_with_retry(connection, cursor, DELETE_OUTDATED_SPARK_BONUS_IDS_SQL)
    rows = [(int(b),) for b in sorted(bonus_ids)]
    if rows:
        executemany_with_retry(connection, cursor, INSERT_OUTDATED_SPARK_BONUS_ID_SQL, rows)


DELETE_PRIORITY_ITEM_IDS_SQL = "DELETE FROM Mythistone.priority_item_ids"
INSERT_PRIORITY_ITEM_ID_SQL = """
  INSERT INTO Mythistone.priority_item_ids (`item_id`, `reason`) VALUES (%s, %s)
"""

def replace_priority_item_ids(connection, cursor, priority_map):
    """Replace the pinned items, ``{item_id: "tier" | "legendary"}`` (the set flips every
    season). The caller commits."""
    execute_with_retry(connection, cursor, DELETE_PRIORITY_ITEM_IDS_SQL)
    rows = [(int(i), reason) for i, reason in sorted(priority_map.items())]
    if rows:
        executemany_with_retry(connection, cursor, INSERT_PRIORITY_ITEM_ID_SQL, rows)


INSERT_MISSIVE_SQL = """
INSERT IGNORE INTO missives (`bonus_id`, `item_id`) VALUES (%s, %s)
"""


def insert_missive(connection, cursor, bonus_id, item_id):
    """Insert a new missive into the database."""
    params = (bonus_id, item_id)
    return execute_with_retry(connection, cursor, INSERT_MISSIVE_SQL, params)


FETCH_MISSIVE_COUNT_SQL = """
SELECT item_id, SUM(run_count) AS total_runs, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_missives
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id
ORDER BY total_runs DESC
"""


FETCH_MISSIVE_COUNT_BY_HERO_SQL = """
SELECT item_id, run_count AS total_runs, max_timed_key, max_depleted_key
FROM Mythistone.global_aggregated_missives
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
ORDER BY total_runs DESC
"""


def fetch_missive_count(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the missive count for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_MISSIVE_COUNT_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_MISSIVE_COUNT_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_EMBELLISHMENT_COUNT_SQL = """
SELECT item_id, SUM(run_count) AS total_runs, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_embellishments
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id
ORDER BY total_runs DESC
"""


FETCH_EMBELLISHMENT_COUNT_BY_HERO_SQL = """
SELECT item_id, run_count AS total_runs, max_timed_key, max_depleted_key
FROM Mythistone.global_aggregated_embellishments
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
ORDER BY total_runs DESC
"""


def fetch_embellishment_count(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the embellishment count for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_EMBELLISHMENT_COUNT_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_EMBELLISHMENT_COUNT_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_CRAFTED_ITEMS_COUNT_SQL = """
SELECT item_id, SUM(run_count) AS total_runs, MAX(max_timed_key) AS max_timed_key, MAX(max_depleted_key) AS max_depleted_key
FROM Mythistone.global_aggregated_crafted_items
WHERE spec_id = %s
  AND season = %s
GROUP BY item_id
ORDER BY total_runs DESC
LIMIT 10
"""


FETCH_CRAFTED_ITEMS_COUNT_BY_HERO_SQL = """
SELECT item_id, run_count AS total_runs, max_timed_key, max_depleted_key
FROM Mythistone.global_aggregated_crafted_items
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
ORDER BY total_runs DESC
LIMIT 10
"""


def fetch_crafted_items_count(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the crafted items count for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_CRAFTED_ITEMS_COUNT_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_CRAFTED_ITEMS_COUNT_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_EMBELLISHMENT_COMPS_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_embellishment_comps
WHERE spec_id = %s
  AND season = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


FETCH_EMBELLISHMENT_COMPS_BY_HERO_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_embellishment_comps
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


def fetch_embellishment_comps(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the embellishment comp counts for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_EMBELLISHMENT_COMPS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_EMBELLISHMENT_COMPS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_CRAFTED_COMPS_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_crafted_comps
WHERE spec_id = %s
  AND season = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 10
"""


FETCH_CRAFTED_COMPS_BY_HERO_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_crafted_comps
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 10
"""


def fetch_crafted_comps(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the crafted item comp counts for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_CRAFTED_COMPS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_CRAFTED_COMPS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_GEM_COMPS_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_gem_comps
WHERE spec_id = %s
  AND season = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


FETCH_GEM_COMPS_BY_HERO_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_gem_comps
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


def fetch_gem_comps(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the gem comp counts for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_GEM_COMPS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_GEM_COMPS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_ENCHANT_COMPS_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_enchant_comps
WHERE spec_id = %s
  AND season = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


FETCH_ENCHANT_COMPS_BY_HERO_SQL = """
SELECT comp, SUM(run_count) AS total_runs, MAX(max_timed_key), MAX(max_depleted_key)
FROM Mythistone.aggregated_enchant_comps
WHERE spec_id = %s
  AND season = %s
  AND hero_talent_id = %s
GROUP BY comp
ORDER BY total_runs DESC
LIMIT 15
"""


def fetch_enchant_comps(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the enchantment comp counts for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_ENCHANT_COMPS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_ENCHANT_COMPS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


# has_priority (5th column) puts combos holding a current tier piece first.
FETCH_TIER_SET_COMPS_SQL = """
SELECT T.comp, SUM(T.run_count) AS total_runs, MAX(T.max_timed_key), MAX(T.max_depleted_key),
       EXISTS (SELECT 1 FROM Mythistone.priority_item_ids P
                WHERE FIND_IN_SET(P.item_id, T.comp)) AS has_priority
FROM Mythistone.aggregated_tier_set_comps T
WHERE T.spec_id = %s
  AND T.season = %s
GROUP BY T.comp
ORDER BY has_priority DESC, total_runs DESC
LIMIT 10
"""


FETCH_TIER_SET_COMPS_BY_HERO_SQL = """
SELECT T.comp, SUM(T.run_count) AS total_runs, MAX(T.max_timed_key), MAX(T.max_depleted_key),
       EXISTS (SELECT 1 FROM Mythistone.priority_item_ids P
                WHERE FIND_IN_SET(P.item_id, T.comp)) AS has_priority
FROM Mythistone.aggregated_tier_set_comps T
WHERE T.spec_id = %s
  AND T.season = %s
  AND T.hero_talent_id = %s
GROUP BY T.comp
ORDER BY has_priority DESC, total_runs DESC
LIMIT 10
"""


def fetch_tier_set_comps(connection, cursor, spec_id, season, hero_talent_id=None):
    """Fetch the tier set comp counts for a specific spec and season from the database."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_TIER_SET_COMPS_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_TIER_SET_COMPS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_TOTAL_SEASON_RUNS_SQL = """
SELECT COUNT(run_id) AS total_runs
FROM runs
WHERE season = %s
"""

PREAGG_TOTAL_SEASON_RUNS_SQL = """
SELECT SUM(total_runs) AS total_runs
FROM aggregated_runs_per_dungeon_per_level
WHERE season = %s
"""


def _fetch_runs_rollup_with_fallback(
    connection, cursor, preagg_sql, fallback_sql, params, fallback_params=None
):
    """Read a nightly runs rollup (aggregated_runs_per_dungeon_per_level,
    aggregated_runs_per_period_per_day, aggregated_record_runs,
    aggregated_dungeon_record_runs); fall back to
    the live full-season runs scan when the rollup is missing (migration not
    applied yet) or holds nothing for the requested season (e.g. the season
    flipped before the nightly pipeline ran). ``fallback_params`` defaults to
    ``params``."""
    try:
        rows = fetch_with_retry(connection, cursor, preagg_sql, params)
    except mysql.connector.DatabaseError as err:
        if err.errno != errorcode.ER_NO_SUCH_TABLE:
            raise
        rows = None
    # A SUM over zero rows yields a single all-NULL row, not an empty set
    if rows and any(
        v is not None for row in rows
        for v in (row.values() if isinstance(row, dict) else row)
    ):
        return rows
    print("nightly runs rollup unavailable or empty, falling back to live runs scan")
    return fetch_with_retry(
        connection, cursor, fallback_sql,
        params if fallback_params is None else fallback_params,
    )


def fetch_total_season_runs(connection, cursor, season):
    """Fetch the total season runs for a specific season from the database."""
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor,
        PREAGG_TOTAL_SEASON_RUNS_SQL, FETCH_TOTAL_SEASON_RUNS_SQL, (season,),
    )
    amount_row = rows[0] if rows else None
    # amount_row might be tuple or dict depending on cursor type
    if not amount_row:
        return 0
    if isinstance(amount_row, dict):
        total_runs = amount_row.get("total_runs", 0)
    else:
        total_runs = amount_row[0] if amount_row[0] is not None else 0
    return total_runs


SEASON_HAS_RUNS_SQL = "SELECT 1 FROM runs WHERE season = %s LIMIT 1"


def season_has_runs(connection, cursor, season):
    """True if the season has any recorded runs — i.e. it is underway. False
    during the pre-season gap or just after a season wipe, when the runs table
    holds nothing for it yet. LIMIT 1 keeps it O(1). Used by the buildPages
    preflight (seasonHasData.py) and the Discord bot's season-not-started guard."""
    rows = fetch_with_retry(connection, cursor, SEASON_HAS_RUNS_SQL, (season,))
    return bool(rows)


FETCH_SEASON_RUNS_FOR_SPEC_SQL = """
SELECT SUM(run_count) AS total_runs
FROM aggregated_spec
WHERE spec_id = %s
"""


def fetch_runs_per_spec(connection, cursor, spec_id):
    """Fetch the total season runs for a specific season+spec and return an int."""
    params = (spec_id,)
    rows = fetch_with_retry(connection, cursor, FETCH_SEASON_RUNS_FOR_SPEC_SQL, params)
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, dict):
        total_runs = row.get("total_runs", 0)
    else:
        total_runs = row[0] if row[0] is not None else 0
    return int(total_runs)


FETCH_SPEC_SAMPLE_SIZE_SQL = """
SELECT MAX(slot_total) AS sample_size FROM (
  SELECT SUM(run_count) AS slot_total
  FROM Mythistone.global_aggregated_equipment
  WHERE spec_id = %s AND season = %s
  GROUP BY slot
) t
"""


def fetch_spec_sample_size(connection, cursor, spec_id, season):
    """Fetch the number of sampled characters for a spec within the ~14-day
    gear-retention window: the busiest slot's total in
    global_aggregated_equipment (every character has e.g. a chest equipped).
    Unlike season-wide run counts, this matches the window the
    enchant/embellishment aggregations cover. Returns an int."""
    params = (spec_id, season)
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_SAMPLE_SIZE_SQL, params)
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, dict):
        sample_size = row.get("sample_size", 0)
    else:
        sample_size = row[0] if row[0] is not None else 0
    return int(sample_size)


FETCH_MAX_KEY_SPEC_SQL = """
WITH maxk AS (
  SELECT spec_id, MAX(keystone_level) AS max_keystone
  FROM aggregated_spec
  WHERE spec_id = %s
  GROUP BY spec_id
),
chosen_run AS (
  SELECT r.*
  FROM runs r
  JOIN maxk m ON r.keystone_level = m.max_keystone
  JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
  WHERE r.season = %s
    AND EXISTS (
    SELECT 1
    FROM run_members rm
    JOIN members mm ON mm.member = rm.member
    WHERE rm.run_id = r.run_id
      AND mm.spec_id = %s
  )
  -- Tie-break equal key levels by time left on the timer (par - duration),
  -- so a run that beat a longer timer by more ranks above a barely-timed
  -- shorter-timer clear even when the latter's raw duration is smaller.
  -- CAST to SIGNED: duration is unsigned, so over-time runs would otherwise
  -- underflow the subtraction and error (BIGINT UNSIGNED out of range).
  ORDER BY (CAST(dd.upgrade_1_duration AS SIGNED) - CAST(r.duration AS SIGNED)) DESC, r.timestamp ASC
  LIMIT 1
)
SELECT cr.*, mb.member AS member_id, mb.spec_id AS member_spec_id
FROM chosen_run cr
JOIN run_members rm ON rm.run_id = cr.run_id
JOIN members mb     ON mb.member = rm.member
ORDER BY mb.member;
"""


def fetch_max_key_run_per_spec(connection, cursor, spec_id, season):
    """Fetch the max key run for a specific spec and season from the database."""
    params = (spec_id, season, spec_id)
    raw = fetch_with_retry(connection, cursor, FETCH_MAX_KEY_SPEC_SQL, params)

    if not raw:
        return None

    rows = list(raw)

    if not rows:
        print("No rows found")
        return None

    # first row contains run-level fields (same for all rows)
    first = rows[0]

    seen = set()
    members = []
    for r in rows:
        mid = r[8]
        mspec = r[9]
        if mid is None:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        members.append(
            {
                "member_id": int(mid),
                "spec_id": int(mspec) if mspec is not None else None,
            }
        )
    top_run = {
        "run_id": int(first[5]) if len(first) > 5 and first[5] is not None else None,
        "dungeon_id": int(first[0])
        if len(first) > 0 and first[0] is not None
        else None,
        "keystone_level": int(first[1])
        if len(first) > 1 and first[1] is not None
        else None,
        "duration": int(first[2]) if len(first) > 2 and first[2] is not None else None,
        "timestamp": int(first[3]) if len(first) > 3 and first[3] is not None else None,
        "faction": first[4] if len(first) > 4 else None,
        "region": first[6] if len(first) > 5 else None,
        "season": int(first[7]) if len(first) > 6 and first[7] is not None else None,
        "members": members,
    }

    return top_run


# A season record run resolved through the nightly aggregated_record_runs pick
# (sp_agg_season_runs). Column order matches FETCH_MAX_KEY_SQL and
# FETCH_LONGEST_KEY_RUN_SQL, the live full-season scans it stands in for.
FETCH_RECORD_RUN_SQL = """
SELECT r.dungeon_id,
       r.keystone_level,
       r.duration,
       r.timestamp,
       r.faction,
       r.run_id,
       r.region,
       r.season,
       rm.member,
       m.spec_id
FROM aggregated_record_runs ar
JOIN runs r               ON r.run_id = ar.run_id
LEFT JOIN run_members rm  ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE ar.season = %s AND ar.record = %s
ORDER BY rm.member;
"""


def _fetch_record_run_rows(connection, cursor, season, record, live_sql):
    return _fetch_runs_rollup_with_fallback(
        connection, cursor, FETCH_RECORD_RUN_SQL, live_sql,
        (season, record), fallback_params=(season,),
    )


FETCH_MAX_KEY_SQL = """
SELECT cr.*, mb.member AS member_id, mb.spec_id AS member_spec_id
FROM runs cr
LEFT JOIN run_members rm ON rm.run_id = cr.run_id
LEFT JOIN members mb     ON mb.member = rm.member
WHERE cr.run_id = (
    -- Highest key level first, then most time left on the timer
    -- (par - duration) so a bigger cushion against a longer timer outranks
    -- a barely-timed clear of a shorter-timer dungeon. CAST to SIGNED because
    -- duration is unsigned; over-time runs would otherwise underflow and error.
    SELECT r.run_id
    FROM runs r
    JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
    WHERE r.season = %s
    ORDER BY r.keystone_level DESC, (CAST(dd.upgrade_1_duration AS SIGNED) - CAST(r.duration AS SIGNED)) DESC, r.run_id ASC
    LIMIT 1
)
ORDER BY mb.member;
"""


def fetch_max_key_run(connection, cursor, season):
    """Fetch the season's highest key run (nightly pick, live scan as fallback)."""
    raw = _fetch_record_run_rows(connection, cursor, season, "highest", FETCH_MAX_KEY_SQL)

    if not raw:
        print(f"No runs found in season {season}")
        return None

    rows = list(raw)

    if not rows:
        print("No rows found")
        return None

    # first row contains run-level fields (same for all rows)
    first = rows[0]

    seen = set()
    members = []
    for r in rows:
        mid = r[8]
        mspec = r[9]
        if mid is None:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        members.append(
            {
                "member_id": int(mid),
                "spec_id": int(mspec) if mspec is not None else None,
            }
        )
    top_run = {
        "run_id": int(first[5]) if len(first) > 5 and first[5] is not None else None,
        "dungeon_id": int(first[0])
        if len(first) > 0 and first[0] is not None
        else None,
        "keystone_level": int(first[1])
        if len(first) > 1 and first[1] is not None
        else None,
        "duration": int(first[2]) if len(first) > 2 and first[2] is not None else None,
        "timestamp": int(first[3]) if len(first) > 3 and first[3] is not None else None,
        "faction": first[4] if len(first) > 4 else None,
        "region": first[6] if len(first) > 5 else None,
        "season": int(first[7]) if len(first) > 6 and first[7] is not None else None,
        "members": members,
    }

    return top_run


FETCH_LONGEST_KEY_RUN_SQL = """
SELECT r.dungeon_id,
       r.keystone_level,
       r.duration,
       r.timestamp,
       r.faction,
       r.run_id,
       r.region,
       r.season,
       rm.member,
       m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT run_id
    FROM runs
    WHERE season = %s
    ORDER BY duration DESC, run_id ASC
    LIMIT 1
)
ORDER BY rm.member;
"""


def fetch_longest_run(connection, cursor, season):
    """
    Fetch the single longest run for a season (ties broken by smallest run_id),
    returning the same top_run dict structure as fetch_max_key_run.
    """
    rows = _fetch_record_run_rows(
        connection, cursor, season, "longest", FETCH_LONGEST_KEY_RUN_SQL
    )

    if not rows:
        print(f"No runs found in season {season}")
        return None

    rows = list(rows)
    if not rows:
        print("No rows found")
        return None

    first = rows[0]

    # collect unique members (preserve first-seen order)
    seen = set()
    members = []
    for r in rows:
        mid = r[8]
        mspec = r[9]
        if mid is None:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        members.append(
            {
                "member_id": int(mid),
                "spec_id": int(mspec) if mspec is not None else None,
            }
        )

    top_run = {
        "run_id": int(first[5]) if len(first) > 5 and first[5] is not None else None,
        "dungeon_id": first[0] if len(first) > 0 else None,
        "keystone_level": int(first[1])
        if len(first) > 1 and first[1] is not None
        else None,
        "duration": int(first[2]) if len(first) > 2 and first[2] is not None else None,
        "timestamp": int(first[3]) if len(first) > 3 and first[3] is not None else None,
        "faction": first[4] if len(first) > 4 else None,
        "region": first[6] if len(first) > 6 else None,
        "season": int(first[7]) if len(first) > 7 and first[7] is not None else None,
        "members": members,
    }

    return top_run


FETCH_SHORTEST_KEY_RUN_SQL = """
SELECT r.dungeon_id,
       r.keystone_level,
       r.duration,
       r.timestamp,
       r.faction,
       r.run_id,
       r.region,
       r.season,
       rm.member,
       m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT run_id
    FROM runs
    WHERE season = %s
    ORDER BY duration ASC, run_id ASC
    LIMIT 1
)
AND duration > 0
ORDER BY rm.member;
"""


def fetch_shortest_run(connection, cursor, season):
    """
    Fetch the single shortest run for a season (ties broken by smallest run_id),
    returning the same top_run dict structure as fetch_max_key_run / fetch_longest_run.
    """
    params = (season,)
    rows = fetch_with_retry(connection, cursor, FETCH_SHORTEST_KEY_RUN_SQL, params)

    if not rows:
        print(f"No runs found in season {season}")
        return None

    rows = list(rows)
    if not rows:
        print("No rows found")
        return None

    first = rows[0]

    # collect unique members (preserve first-seen order)
    seen = set()
    members = []
    for r in rows:
        mid = r[8]
        mspec = r[9]
        if mid is None:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        members.append(
            {
                "member_id": int(mid),
                "spec_id": int(mspec) if mspec is not None else None,
            }
        )

    top_run = {
        "run_id": int(first[5]) if len(first) > 5 and first[5] is not None else None,
        "dungeon_id": first[0] if len(first) > 0 else None,
        "keystone_level": int(first[1])
        if len(first) > 1 and first[1] is not None
        else None,
        "duration": int(first[2]) if len(first) > 2 and first[2] is not None else None,
        "timestamp": int(first[3]) if len(first) > 3 and first[3] is not None else None,
        "faction": first[4] if len(first) > 4 else None,
        "region": first[6] if len(first) > 6 else None,
        "season": int(first[7]) if len(first) > 7 and first[7] is not None else None,
        "members": members,
    }

    return top_run


FETCH_SPEC_UPGRADE_SQL = """
SELECT upgrade_tier, sum(run_count) 
FROM Mythistone.aggregated_spec
WHERE spec_id = %s
GROUP BY upgrade_tier 

"""


def fetch_spec_upgrade(connection, cursor, spec_id):
    params = (spec_id,)
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_UPGRADE_SQL, params)
    if not rows:
        return []
    upgrades = [{"upgrade_tier": row[0], "run_count": row[1]} for row in rows]
    upgrades.sort(
        key=lambda x: (
            x["upgrade_tier"] != "depleted",
            int(x["upgrade_tier"]) if x["upgrade_tier"] != "depleted" else -1,
        )
    )
    return upgrades


INSERT_PERIODS_SQL = """
INSERT IGNORE INTO Mythistone.season_periods (region, period_id, start_timestamp, end_timestamp, season) VALUES(%s, %s, %s, %s, %s);
"""


def insert_season_periods(
    connection, cursor, region, period_id, start_timestamp, end_timestamp, season
):
    """Insert the initial season periods into the database."""
    val = (region, period_id, start_timestamp, end_timestamp, season)
    execute_with_retry(connection, cursor, INSERT_PERIODS_SQL, val)
    return cursor.lastrowid


FETCH_SPEC_RUN_COUNTS = """
SELECT spec_id, SUM(run_count) AS count
FROM Mythistone.aggregated_spec
GROUP BY spec_id
ORDER BY count DESC
"""


def fetch_spec_run_counts(connection, cursor):
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_RUN_COUNTS, None)
    if not rows:
        return []
    return [{"id": int(row[0]), "count": int(row[1])} for row in rows]


FETCH_SPEC_RUN_COUNTS_PER_LEVEL = """
SELECT spec_id, keystone_level, SUM(run_count) AS count
FROM Mythistone.aggregated_spec
WHERE upgrade_tier <> 'depleted'
GROUP BY spec_id, keystone_level
ORDER BY spec_id, keystone_level;
"""


def fetch_spec_run_counts_per_level(connection, cursor):
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_RUN_COUNTS_PER_LEVEL, None)
    if not rows:
        return []
    return [
        {"spec_id": row[0], "keystone_level": row[1], "count": row[2]} for row in rows
    ]


FETCH_TOP50_AVG_SCORE_SQL = """
SELECT spec_id, AVG(score) AS avg_score, COUNT(*) AS player_count
FROM (
    SELECT DISTINCT spec_id, `rank`, score
    FROM Mythistone.top_player_loadouts
    WHERE season = %s AND `rank` <= 50 AND score IS NOT NULL
) p
GROUP BY spec_id;
"""


def fetch_top50_avg_score(connection, cursor, season):
    rows = fetch_with_retry(connection, cursor, FETCH_TOP50_AVG_SCORE_SQL, (season,))
    if not rows:
        return []
    return [
        {"spec_id": int(row[0]), "avg_score": float(row[1]), "player_count": int(row[2])}
        for row in rows
    ]


FETCH_SPEC_MEAN_CHAR_SCORE_ABOVE_SQL = """
SELECT spec_id, AVG(spec_score) AS mean_score, COUNT(*) AS char_count
FROM Mythistone.aggregated_character_spec_score
WHERE season = %s AND spec_score >= %s
GROUP BY spec_id;
"""


def fetch_spec_mean_character_score_above(connection, cursor, season, min_score):
    """Per spec, the mean character score of characters whose spec score (sum of
    their best per-dungeon ratings, all dungeons present) clears ``min_score``
    (the top-1% cutoff). ``char_count`` is that spec's top-1% character
    population."""
    rows = fetch_with_retry(
        connection,
        cursor,
        FETCH_SPEC_MEAN_CHAR_SCORE_ABOVE_SQL,
        (season, min_score),
    )
    if not rows:
        return []
    return [
        {"spec_id": int(row[0]), "mean_score": float(row[1]), "char_count": int(row[2])}
        for row in rows
    ]


# Upgrade-tier split of a `runs r` / `dungeon_data dd` join. Shared by the live
# per-period reads below so they bucket runs exactly like
# sp_agg_season_runs.
_RUN_TIER_COUNTS_SQL = """
  SUM(CASE WHEN r.duration <= dd.upgrade_3_duration THEN 1 ELSE 0 END) AS tier_3,
  SUM(CASE WHEN r.duration <= dd.upgrade_2_duration
               AND r.duration > dd.upgrade_3_duration THEN 1 ELSE 0 END) AS tier_2,
  SUM(CASE WHEN r.duration <= dd.upgrade_1_duration
               AND r.duration > dd.upgrade_2_duration THEN 1 ELSE 0 END) AS tier_1,
  SUM(CASE WHEN r.duration > dd.upgrade_1_duration THEN 1 ELSE 0 END) AS depleted,
  COUNT(*) AS total_runs"""

PREAGG_RUNS_PER_PERIOD_PER_DAY_SQL = """
SELECT region, period_id, day_in_week,
       SUM(tier_3), SUM(tier_2), SUM(tier_1), SUM(depleted), SUM(total_runs)
FROM aggregated_runs_per_period_per_day
WHERE season = %s
GROUP BY region, period_id, day_in_week;
"""

LIVE_RUNS_PER_PERIOD_PER_DAY_SQL = f"""
SELECT
  r.region,
  sp.period_id,
  LEAST(GREATEST(FLOOR((r.timestamp - sp.start_timestamp) / 86400000) + 1, 1), 7) AS day_in_week,{_RUN_TIER_COUNTS_SQL}
FROM runs r
JOIN season_periods sp
  ON sp.region = r.region
 AND sp.season = r.season
 AND r.timestamp >= sp.start_timestamp
 AND r.timestamp <  sp.end_timestamp
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
WHERE r.season = %s
GROUP BY r.region, sp.period_id, day_in_week;
"""


def fetch_runs_per_period_per_day(connection, cursor, season):
    """Season run counts per (region, reset period, day of that region's week),
    split by upgrade tier. Feeds the dashboard "Keys per Week" card and the
    season week-1 daily "Key Throughput" lines.

    Reads the nightly aggregated_runs_per_period_per_day rollup
    (sp_agg_season_runs) instead of range-joining the whole runs
    table against season_periods at page-build time. day is region-relative
    (days counted from that region's own period start), and the (region, period)
    set matches aggregated_key_throughput because both procs use one join.
    """
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor,
        PREAGG_RUNS_PER_PERIOD_PER_DAY_SQL, LIVE_RUNS_PER_PERIOD_PER_DAY_SQL, (season,),
    )
    return [
        {
            "region": row[0],
            "period_id": int(row[1]),
            "day": int(row[2]),
            "upgrade_3": int(row[3]),
            "upgrade_2": int(row[4]),
            "upgrade_1": int(row[5]),
            "depleted": int(row[6]),
            "total_runs": int(row[7]),
        }
        for row in rows or []
    ]


FETCH_SEASON_PERIOD_WEEKS_SQL = """
-- week number per (season, region) without window functions
SELECT
  sp.region,
  sp.period_id,
  (
    SELECT COUNT(*)
    FROM season_periods sp2
    WHERE sp2.season = sp.season
      AND sp2.region = sp.region
      AND (
           sp2.start_timestamp < sp.start_timestamp
           OR (sp2.start_timestamp = sp.start_timestamp AND sp2.period_id <= sp.period_id)
      )
  ) AS week_number
FROM season_periods sp
WHERE sp.season = %s;
"""


def fetch_season_period_weeks(connection, cursor, season):
    """{(region, period_id): week number}, ranking each region's periods by
    start within the season, so regions with different period ids for the same
    reset week land in one weekly bucket."""
    rows = fetch_with_retry(connection, cursor, FETCH_SEASON_PERIOD_WEEKS_SQL, (season,))
    return {(row[0].lower(), int(row[1])): int(row[2]) for row in rows or []}


# Newest run of one region at/after a timestamp. The lower bound plus the
# descending LIMIT 1 keep this on runs_timestamp_IDX: it stops at the first
# matching row instead of scanning the season.
FETCH_REGION_LATEST_RUN_SINCE = """
SELECT timestamp
FROM runs
WHERE season = %s AND region = %s AND timestamp >= %s
ORDER BY timestamp DESC
LIMIT 1;
"""


def fetch_region_run_extent(connection, cursor, season, region_since):
    """{region: latest run timestamp} for every region in ``region_since``
    ({region: lower-bound ts}) that has a run at or after its bound. The
    dashboard generator's period self-heal passes each region's last known
    season_period end, so a region appears here exactly when its current period
    is missing from season_periods."""
    extents = {}
    for region, since_ts in region_since.items():
        rows = fetch_with_retry(
            connection, cursor, FETCH_REGION_LATEST_RUN_SINCE, (season, region, since_ts)
        )
        if rows:
            extents[region] = int(rows[0][0])
    return extents


# Per-day run counts + latest run ts for one (region, period) window straight
# from runs, with the same day/tier bucketing as sp_agg_season_runs.
# The timestamp range keeps it on runs_timestamp_IDX.
FETCH_PERIOD_RUNS_PER_DAY = f"""
-- params: (period start, season, region, period start, period end)
SELECT
  LEAST(GREATEST(FLOOR((r.timestamp - %s) / 86400000) + 1, 1), 7) AS day_in_week,{_RUN_TIER_COUNTS_SQL},
  MAX(r.timestamp) AS max_ts
FROM runs r
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
WHERE r.season = %s AND r.region = %s AND r.timestamp >= %s AND r.timestamp < %s
GROUP BY day_in_week;
"""


def fetch_period_runs_per_day(connection, cursor, season, region, start_ts, end_ts):
    """Live rows for one (region, period) window, shaped like
    fetch_runs_per_period_per_day minus region/period_id and plus ``max_ts``.
    Lets the self-heal fold a just-healed period into this render without
    waiting for the nightly rollups to pick it up."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_PERIOD_RUNS_PER_DAY,
        (start_ts, season, region, start_ts, end_ts),
    )
    return [
        {
            "day": int(row[0]),
            "upgrade_3": int(row[1]),
            "upgrade_2": int(row[2]),
            "upgrade_1": int(row[3]),
            "depleted": int(row[4]),
            "total_runs": int(row[5]),
            "max_ts": int(row[6]),
        }
        for row in rows or []
    ]


FETCH_KEY_THROUGHPUT_SQL = """
SELECT region, period_id, run_count, max_ts
FROM aggregated_key_throughput
WHERE season = %s
ORDER BY period_id, region;
"""


def fetch_key_throughput(connection, cursor, season):
    """
    Per-region, per-period key throughput for the dashboard "Key Throughput"
    chart.

    Reads the pre-aggregated `aggregated_key_throughput` table (populated by the
    ev_update_key_throughput event) rather than scanning the full runs table at
    page-build time. Returns one row per (region, period): run count and the
    latest recorded run timestamp (max_ts). Period start/end bounds are static
    and supplied by the caller from data/static/periods.json; keys-per-minute is
    derived as count / period length, so a collection gap shrinks the count
    rather than inflating the rate.
    """
    params = (season,)
    rows = fetch_with_retry(connection, cursor, FETCH_KEY_THROUGHPUT_SQL, params)
    if not rows:
        return []
    return [
        {
            "region": row[0],
            "period_id": int(row[1]),
            "run_count": int(row[2]) if row[2] is not None else 0,
            "max_ts": int(row[3]) if row[3] is not None else None,
        }
        for row in rows
    ]


FETCH_COMPLETION_HEATMAP_SQL = """
SELECT region, day_of_week, hour_of_day, run_count
FROM aggregated_completion_heatmap
WHERE season = %s
ORDER BY region, day_of_week, hour_of_day;
"""


def fetch_completion_heatmap(connection, cursor, season):
    """
    Per-region day-of-week x hour-of-day completion counts for the dashboard
    "When are keys completed?" heatmap.

    Reads the pre-aggregated `aggregated_completion_heatmap` table (rebuilt by
    the nightly pipeline's sp_agg_season_runs step) rather than scanning
    the full runs table at page-build time. day_of_week is 0=Sunday..6=Saturday and
    hour_of_day is 0-23, both in UTC — matching JS Date.getUTCDay() so the
    client can rotate the grid into the viewer's local time.
    """
    params = (season,)
    rows = fetch_with_retry(connection, cursor, FETCH_COMPLETION_HEATMAP_SQL, params)
    if not rows:
        return []
    return [
        {
            "region": row[0],
            "day": int(row[1]),
            "hour": int(row[2]),
            "count": int(row[3]) if row[3] is not None else 0,
        }
        for row in rows
    ]


DUNGEON_UPGRADES_SQL = """
SELECT
  r.dungeon_id,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_3_duration IS NOT NULL
               AND r.duration <= dd.upgrade_3_duration THEN 1 ELSE 0 END) AS tier_3,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_2_duration IS NOT NULL
               AND r.duration <= dd.upgrade_2_duration
               AND NOT (r.duration <= dd.upgrade_3_duration) THEN 1 ELSE 0 END) AS tier_2,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_1_duration IS NOT NULL
               AND r.duration <= dd.upgrade_1_duration
               AND NOT (r.duration <= dd.upgrade_2_duration) THEN 1 ELSE 0 END) AS tier_1,
  SUM(CASE WHEN r.duration IS NULL
               OR (dd.upgrade_1_duration IS NOT NULL AND r.duration > dd.upgrade_1_duration)
               THEN 1 ELSE 0 END) AS depleted,
  COUNT(*) AS total_runs
FROM runs r
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
WHERE r.season = %s
GROUP BY r.dungeon_id
ORDER BY total_runs DESC;
"""

PREAGG_RUNS_PER_DUNGEON_SQL = """
SELECT
  dungeon_id,
  SUM(tier_3)     AS tier_3,
  SUM(tier_2)     AS tier_2,
  SUM(tier_1)     AS tier_1,
  SUM(depleted)   AS depleted,
  SUM(total_runs) AS total_runs
FROM aggregated_runs_per_dungeon_per_level
WHERE season = %s
GROUP BY dungeon_id
ORDER BY total_runs DESC;
"""


def fetch_runs_per_dungeon(connection, cursor, season):
    params = (season,)
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor, PREAGG_RUNS_PER_DUNGEON_SQL, DUNGEON_UPGRADES_SQL, params
    )
    if not rows:
        return []
        
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append({
                "dungeon_id": row["dungeon_id"],
                "upgrade_3": int(row["tier_3"]),
                "upgrade_2": int(row["tier_2"]),
                "upgrade_1": int(row["tier_1"]),
                "depleted": int(row["depleted"]),
                "total_runs": int(row["total_runs"]),
            })
        else:
            out.append({
                "dungeon_id": row[0],
                "upgrade_3": int(row[1]),
                "upgrade_2": int(row[2]),
                "upgrade_1": int(row[3]),
                "depleted": int(row[4]),
                "total_runs": int(row[5]),
            })
    return out


FETCH_SPEC_UPGRADES_SQL = """
SELECT
    spec_id,
    keystone_level,
    SUM(CASE WHEN upgrade_tier = '3' THEN run_count ELSE 0 END) AS tier_3,
    SUM(CASE WHEN upgrade_tier = '2' THEN run_count ELSE 0 END) AS tier_2,
    SUM(CASE WHEN upgrade_tier = '1' THEN run_count ELSE 0 END) AS tier_1,
    SUM(CASE WHEN upgrade_tier = 'depleted' THEN run_count ELSE 0 END) AS depleted,
    SUM(run_count) AS total_runs
FROM aggregated_spec
GROUP BY spec_id, keystone_level
ORDER BY total_runs DESC;

"""


def fetch_spec_upgrades(connection, cursor):
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_UPGRADES_SQL, None)
    if not rows:
        return []
    return [
        {
            "spec_id": int(row[0]),
            "keystone_level": int(row[1]),
            "upgrade_3": int(row[2]),
            "upgrade_2": int(row[3]),
            "upgrade_1": int(row[4]),
            "depleted": int(row[5]),
            "total_runs": int(row[6]),
        }
        for row in rows
    ]


# aggregated_spec is keyed per hero tree; hero_talent_id 0 means the tree was unknown.
FETCH_SPEC_HERO_UPGRADES_SQL = """
SELECT
    spec_id,
    hero_talent_id,
    keystone_level,
    SUM(CASE WHEN upgrade_tier = '3' THEN run_count ELSE 0 END) AS tier_3,
    SUM(CASE WHEN upgrade_tier = '2' THEN run_count ELSE 0 END) AS tier_2,
    SUM(CASE WHEN upgrade_tier = '1' THEN run_count ELSE 0 END) AS tier_1,
    SUM(CASE WHEN upgrade_tier = 'depleted' THEN run_count ELSE 0 END) AS depleted,
    SUM(run_count) AS total_runs
FROM aggregated_spec
WHERE hero_talent_id <> 0
GROUP BY spec_id, hero_talent_id, keystone_level
ORDER BY total_runs DESC;
"""


def fetch_spec_hero_upgrades(connection, cursor):
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_HERO_UPGRADES_SQL, None)
    if not rows:
        return []
    return [
        {
            "spec_id": int(row[0]),
            "hero_talent_id": int(row[1]),
            "keystone_level": int(row[2]),
            "upgrade_3": int(row[3]),
            "upgrade_2": int(row[4]),
            "upgrade_1": int(row[5]),
            "depleted": int(row[6]),
            "total_runs": int(row[7]),
        }
        for row in rows
    ]


FETCH_SPEC_UPGRADES_ABOVE_LEVEL_SQL = """
SELECT
    spec_id,
    keystone_level,
    SUM(CASE WHEN upgrade_tier = '3' THEN run_count ELSE 0 END) AS tier_3,
    SUM(CASE WHEN upgrade_tier = '2' THEN run_count ELSE 0 END) AS tier_2,
    SUM(CASE WHEN upgrade_tier = '1' THEN run_count ELSE 0 END) AS tier_1,
    SUM(CASE WHEN upgrade_tier = 'depleted' THEN run_count ELSE 0 END) AS depleted,
    SUM(run_count) AS total_runs
FROM aggregated_spec
WHERE keystone_level > %s
GROUP BY spec_id, keystone_level
ORDER BY total_runs DESC;

"""


def fetch_spec_upgrades_above_level(connection, cursor, min_keylevel=15):
    params = (min_keylevel,)
    rows = fetch_with_retry(
        connection, cursor, FETCH_SPEC_UPGRADES_ABOVE_LEVEL_SQL, params
    )
    if not rows:
        return []
    return [
        {
            "spec_id": int(row[0]),
            "keystone_level": int(row[1]),
            "upgrade_3": int(row[2]),
            "upgrade_2": int(row[3]),
            "upgrade_1": int(row[4]),
            "depleted": int(row[5]),
            "total_runs": int(row[6]),
        }
        for row in rows
    ]


FETCH_UPGRADES_FOR_SPECS_SQL = """
SELECT
    keystone_level,
    SUM(CASE WHEN upgrade_tier = '3' THEN run_count ELSE 0 END) AS tier_3,
    SUM(CASE WHEN upgrade_tier = '2' THEN run_count ELSE 0 END) AS tier_2,
    SUM(CASE WHEN upgrade_tier = '1' THEN run_count ELSE 0 END) AS tier_1,
    SUM(CASE WHEN upgrade_tier = 'depleted' THEN run_count ELSE 0 END) AS depleted,
    SUM(run_count) AS total_runs
FROM aggregated_spec
WHERE spec_id IN ({placeholders}) and keystone_level > %s
GROUP BY keystone_level
ORDER BY total_runs DESC;

"""


def fetch_upgrade_for_specs(connection, cursor, specs, min_keylevel=15):
    spec_placeholder = ",".join(["%s"] * len(specs))
    specs_clean = [str(i) for i in specs]
    sql = FETCH_UPGRADES_FOR_SPECS_SQL.format(placeholders=spec_placeholder)
    params = specs_clean + [min_keylevel]
    rows = fetch_with_retry(connection, cursor, sql, params)
    if not rows:
        return []
    return [
        {
            "keystone_level": int(row[0]),
            "upgrade_3": int(row[1]),
            "upgrade_2": int(row[2]),
            "upgrade_1": int(row[3]),
            "depleted": int(row[4]),
            "total_runs": int(row[5]),
        }
        for row in rows
    ]


DUNGEON_UPGRADES_PER_KEYLEVEL_SQL = """
SELECT
  r.dungeon_id,
  r.keystone_level,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_3_duration IS NOT NULL
               AND r.duration <= dd.upgrade_3_duration THEN 1 ELSE 0 END) AS tier_3,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_2_duration IS NOT NULL
               AND r.duration <= dd.upgrade_2_duration
               AND NOT (r.duration <= dd.upgrade_3_duration) THEN 1 ELSE 0 END) AS tier_2,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_1_duration IS NOT NULL
               AND r.duration <= dd.upgrade_1_duration
               AND NOT (r.duration <= dd.upgrade_2_duration) THEN 1 ELSE 0 END) AS tier_1,
  SUM(CASE WHEN r.duration IS NULL
               OR (dd.upgrade_1_duration IS NOT NULL AND r.duration > dd.upgrade_1_duration)
               THEN 1 ELSE 0 END) AS depleted,
  COUNT(*) AS total_runs
FROM runs r
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
WHERE r.season = %s
GROUP BY r.dungeon_id, r.keystone_level
"""

PREAGG_RUNS_PER_DUNGEON_PER_LEVEL_SQL = """
SELECT dungeon_id, keystone_level, tier_3, tier_2, tier_1, depleted, total_runs
FROM aggregated_runs_per_dungeon_per_level
WHERE season = %s
"""


def fetch_runs_per_dungeon_per_level(connection, cursor, season):
    params = (season,)
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor,
        PREAGG_RUNS_PER_DUNGEON_PER_LEVEL_SQL, DUNGEON_UPGRADES_PER_KEYLEVEL_SQL, params,
    )
    if not rows:
        return []
    
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append({
                "dungeon_id": row["dungeon_id"],
                "keystone_level": int(row["keystone_level"]),
                "upgrade_3": int(row["tier_3"]),
                "upgrade_2": int(row["tier_2"]),
                "upgrade_1": int(row["tier_1"]),
                "depleted": int(row["depleted"]),
                "total_runs": int(row["total_runs"]),
            })
        else:
            out.append({
                "dungeon_id": row[0],
                "keystone_level": int(row[1]),
                "upgrade_3": int(row[2]),
                "upgrade_2": int(row[3]),
                "upgrade_1": int(row[4]),
                "depleted": int(row[5]),
                "total_runs": int(row[6]),
            })
    return out


FETCH_MAX_TIMED_LEVEL_PER_DUNGEON_SQL = """
SELECT dd.dungeon_id,
       (SELECT r.keystone_level
        FROM runs r
        WHERE r.season = %s
          AND r.dungeon_id = dd.dungeon_id
          AND r.duration <= dd.upgrade_1_duration
        -- dungeon_id is constant here; naming it lets the optimizer walk the
        -- index backward instead of sorting all of the dungeon's runs
        ORDER BY r.dungeon_id DESC, r.keystone_level DESC
        LIMIT 1) AS max_timed_level
FROM dungeon_data dd
WHERE dd.upgrade_1_duration IS NOT NULL
"""


def fetch_max_timed_level_per_dungeon(connection, cursor, season):
    """Highest TIMED key level per dungeon from the LIVE runs table.

    upgrade_1_duration is the timer, so duration <= upgrade_1_duration captures
    every timed run (including +2/+3). Read live rather than from the
    aggregated_runs_per_dungeon_per_level rollup: that rollup rebuilds on a
    slower cadence than the page build, so a freshly-timed higher key can be
    missing from it and leave the tierlist ceiling (and tier ordering) stale.

    Walks each dungeon's runs from the top key level down and stops at the first
    timed one, so it reads a handful of rows per dungeon. Grouping the whole
    season instead examined every run of it.

    Returns {str(dungeon_id): int(max_timed_level)}; a dungeon without a timed
    run is left out.
    """
    rows = fetch_with_retry(
        connection, cursor, FETCH_MAX_TIMED_LEVEL_PER_DUNGEON_SQL, (season,)
    )
    out = {}
    for row in rows or []:
        if isinstance(row, dict):
            did = row.get("dungeon_id")
            lvl = row.get("max_timed_level")
        else:
            did, lvl = row[0], row[1]
        if did is None or lvl is None:
            continue
        out[str(did)] = int(lvl)
    return out


DUNGEON_UPGRADES_PER_KEYLEVEL_ABOVE_LEVEL_SQL = """
SELECT
  r.dungeon_id,
  r.keystone_level,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_3_duration IS NOT NULL
               AND r.duration <= dd.upgrade_3_duration THEN 1 ELSE 0 END) AS tier_3,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_2_duration IS NOT NULL
               AND r.duration <= dd.upgrade_2_duration
               AND NOT (r.duration <= dd.upgrade_3_duration) THEN 1 ELSE 0 END) AS tier_2,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_1_duration IS NOT NULL
               AND r.duration <= dd.upgrade_1_duration
               AND NOT (r.duration <= dd.upgrade_2_duration) THEN 1 ELSE 0 END) AS tier_1,
  SUM(CASE WHEN r.duration IS NULL
               OR (dd.upgrade_1_duration IS NOT NULL AND r.duration > dd.upgrade_1_duration)
               THEN 1 ELSE 0 END) AS depleted,
  COUNT(*) AS total_runs
FROM runs r
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
WHERE r.season = %s AND r.keystone_level > %s
GROUP BY r.dungeon_id, r.keystone_level
"""

PREAGG_RUNS_PER_DUNGEON_PER_LEVEL_ABOVE_LEVEL_SQL = """
SELECT dungeon_id, keystone_level, tier_3, tier_2, tier_1, depleted, total_runs
FROM aggregated_runs_per_dungeon_per_level
WHERE season = %s AND keystone_level > %s
"""


def fetch_runs_per_dungeon_per_level_above_level(
    connection, cursor, season, min_keylevel=15
):
    params = (season, min_keylevel)
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor,
        PREAGG_RUNS_PER_DUNGEON_PER_LEVEL_ABOVE_LEVEL_SQL,
        DUNGEON_UPGRADES_PER_KEYLEVEL_ABOVE_LEVEL_SQL, params,
    )
    if not rows:
        return []
    return [
        {
            "dungeon_id": int(row[0]),
            "keystone_level": int(row[1]),
            "upgrade_3": int(row[2]),
            "upgrade_2": int(row[3]),
            "upgrade_1": int(row[4]),
            "depleted": int(row[5]),
            "total_runs": int(row[6]),
        }
        for row in rows
    ]


DUNGEON_TIMED_RUNS_LAST_TWO_PERIODS_SQL = """
-- params: (season, season)
SELECT
  sp.period_id,
  r.dungeon_id,
  SUM(CASE WHEN r.duration IS NOT NULL
               AND dd.upgrade_1_duration IS NOT NULL
               AND r.duration <= dd.upgrade_1_duration THEN 1 ELSE 0 END) AS timed_runs
FROM (
  SELECT MAX(period_id) AS cur_period
  FROM season_periods
  WHERE season = %s
    AND start_timestamp <= CAST(UNIX_TIMESTAMP() * 1000 AS UNSIGNED)
) AS latest
JOIN season_periods sp
  ON sp.season = %s
 AND sp.period_id >= latest.cur_period - 1
JOIN runs r
  ON r.region = sp.region
 AND r.season = sp.season
 AND r.timestamp >= sp.start_timestamp
 AND r.timestamp < sp.end_timestamp
JOIN dungeon_data dd ON dd.dungeon_id = r.dungeon_id
GROUP BY sp.period_id, r.dungeon_id
"""

PREAGG_DUNGEON_TIMED_RUNS_LAST_TWO_PERIODS_SQL = """
-- params: (season, season)
SELECT
  a.period_id,
  a.dungeon_id,
  SUM(a.tier_3 + a.tier_2 + a.tier_1) AS timed_runs
FROM (
  SELECT MAX(period_id) AS cur_period
  FROM season_periods
  WHERE season = %s
    AND start_timestamp <= CAST(UNIX_TIMESTAMP() * 1000 AS UNSIGNED)
) AS latest
JOIN aggregated_runs_per_period_per_day a
  ON a.season = %s
 AND a.period_id >= latest.cur_period - 1
GROUP BY a.period_id, a.dungeon_id
"""


def fetch_dungeon_timed_runs_last_two_periods(connection, cursor, season):
    """Timed-run counts per dungeon for the two most recent weekly periods that
    have started (per-region reset windows from season_periods). Feeds the
    week-over-week trend panel on the dungeon popularity image."""
    params = (season, season)
    rows = _fetch_runs_rollup_with_fallback(
        connection, cursor,
        PREAGG_DUNGEON_TIMED_RUNS_LAST_TWO_PERIODS_SQL,
        DUNGEON_TIMED_RUNS_LAST_TWO_PERIODS_SQL, params,
    )
    if not rows:
        return []
    return [
        {
            "period_id": int(row[0]),
            "dungeon_id": row[1],
            "timed_runs": int(row[2]),
        }
        for row in rows
    ]


FETCH_SPEC_TALENT_OVERVIEW_SQL = """
SELECT talent_id, SUM(run_count) AS count
FROM Mythistone.aggregated_spec_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s
GROUP BY aht.talent_id
ORDER BY count DESC
"""


def fetch_spec_talent_overview(connection, cursor, spec_id, season):
    params = (spec_id, season)
    rows = fetch_with_retry(connection, cursor, FETCH_SPEC_TALENT_OVERVIEW_SQL, params)
    if not rows:
        return []
    return [{"talent_id": int(row[0]), "count": int(row[1])} for row in rows]


FETCH_GROUPBUFFS_SQL_TEMPLATE = """
SELECT
  COUNT(*) AS total_runs,
  {select_cols}
FROM (
  SELECT
    r.run_id,
    {has_cols}
  FROM runs r
  LEFT JOIN run_members rm ON rm.run_id = r.run_id
  LEFT JOIN members m ON m.member = rm.member
  WHERE r.season = %s
    AND r.keystone_level > %s
    AND r.timestamp >= CAST(UNIX_TIMESTAMP(NOW() - INTERVAL %s DAY) * 1000 AS UNSIGNED)
  GROUP BY r.run_id
) sub;
"""


def build_simple_groupbuffs_query(groupbuffs):
    """
    groupbuffs: list of dicts like {"name": "Arcane Intellect", "spec_ids": [62,63,64]}
    returns: sql string and number of buffs (for result mapping)
    """
    has_cols = []
    select_cols = []
    for i, buff in enumerate(groupbuffs):
        has_alias = f"has_{i}"
        runs_alias = f"runs_{i}"
        pct_alias = f"pct_{i}"

        spec_ids = buff.get("specIDs", [])
        if not spec_ids:
            # no specs -> always 0
            has_expr = "0"
        else:
            # safe because we convert to ints here
            ids = ",".join(str(int(x)) for x in spec_ids)
            has_expr = f"COALESCE(MAX(m.spec_id IN ({ids})), 0)"

        has_cols.append(f"{has_expr} AS {has_alias}")
        select_cols.append(f"SUM({has_alias}) AS {runs_alias}")
        select_cols.append(
            f"ROUND(100.0 * SUM({has_alias}) / NULLIF(COUNT(*), 0), 4) AS {pct_alias}"
        )
    return FETCH_GROUPBUFFS_SQL_TEMPLATE.format(
        has_cols=",\n    ".join(has_cols), select_cols=",\n  ".join(select_cols)
    ), len(groupbuffs)


# The window and level floor sp_agg_groupbuff_spec_sets builds its rollup for.
GROUPBUFF_ROLLUP_DAYS = 14
GROUPBUFF_ROLLUP_MIN_LEVEL = 10

FETCH_GROUPBUFF_SPEC_SETS_SQL = """
SELECT spec_set, SUM(run_count) AS run_count
FROM aggregated_groupbuff_spec_sets
WHERE season = %s AND keystone_level > %s
GROUP BY spec_set
"""


def _groupbuffs_stats_from_rollup(connection, cursor, groupbuffs, season, keystone_threshold):
    """fetch_groupbuffs_stats from the nightly spec-set rollup, or None when the
    rollup is missing or holds nothing for the season (the caller then scans live)."""
    try:
        rows = fetch_with_retry(
            connection, cursor, FETCH_GROUPBUFF_SPEC_SETS_SQL,
            (int(season), int(keystone_threshold)),
        )
    except mysql.connector.DatabaseError as err:
        if err.errno != errorcode.ER_NO_SUCH_TABLE:
            raise
        return None
    if not rows:
        return None

    sets = []
    for row in rows:
        spec_set, runs = (row["spec_set"], row["run_count"]) if isinstance(row, dict) else row
        sets.append(({int(s) for s in spec_set.split(",") if s}, int(runs)))
    total_runs = sum(runs for _, runs in sets)
    buffs_out = []
    for buff in groupbuffs:
        buff_specs = {int(x) for x in buff.get("specIDs", [])}
        runs = sum(n for specs, n in sets if specs & buff_specs)
        # same rounding as the live query's ROUND(..., 4)
        pct = float((Decimal(100 * runs) / Decimal(total_runs)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP)) if total_runs else 0.0
        buffs_out.append({"id": buff.get("id"), "runs": runs, "pct": pct})
    return {"total_runs": total_runs, "buffs": buffs_out}


def fetch_groupbuffs_stats(
    connection, cursor, groupbuffs, season, keystone_threshold=11, days_back=14
):
    """
    Executes the dynamically built SQL and returns:
      {"total_runs": int, "buffs": [ { "name":..., "spec_ids":..., "runs":int, "pct":float }, ... ] }
    - Uses fetch_with_retry(connection, cursor, sql, params) if available; otherwise uses cursor.execute.
    """
    rollup = None
    if (int(days_back) == GROUPBUFF_ROLLUP_DAYS
            and int(keystone_threshold) + 1 >= GROUPBUFF_ROLLUP_MIN_LEVEL):
        rollup = _groupbuffs_stats_from_rollup(
            connection, cursor, groupbuffs, season, keystone_threshold)
    if rollup is not None:
        return rollup

    sql, n = build_simple_groupbuffs_query(groupbuffs)
    params = (int(season), int(keystone_threshold), int(days_back))

    rows = fetch_with_retry(connection, cursor, sql, params)

    if not rows:
        return {"total_runs": 0, "buffs": []}

    row = rows[0]
    total_runs = int(row[0] or 0)
    buffs_out = []
    off = 1
    for i, buff in enumerate(groupbuffs):
        runs = int(row[off] or 0)
        pct = float(row[off + 1] or 0.0)
        buffs_out.append({"id": buff.get("id"), "runs": runs, "pct": pct})
        off += 2

    return {"total_runs": total_runs, "buffs": buffs_out}


FETCH_CLASS_TALENT_OVERVIEW_SQL = """
SELECT talent_id, SUM(run_count) AS count
FROM Mythistone.aggregated_class_talent aht 
WHERE aht.spec_id = %s AND aht.season = %s
GROUP BY aht.talent_id
ORDER BY count DESC
"""


def fetch_class_talent_overview(connection, cursor, spec_id, season):
    params = (spec_id, season)
    rows = fetch_with_retry(connection, cursor, FETCH_CLASS_TALENT_OVERVIEW_SQL, params)
    if not rows:
        return []
    return [{"talent_id": int(row[0]), "count": int(row[1])} for row in rows]


FETCH_STATS_SQL = """
SELECT
  SUM(run_count) AS run_count,
  stat,
  SUM(avg_percent * run_count) / NULLIF(SUM(CASE WHEN avg_percent IS NULL THEN 0 ELSE run_count END), 0) AS avg_percent,
  ROUND(SUM(avg_raw * run_count) / NULLIF(SUM(run_count), 0)) AS avg_raw,
  MIN(min_raw) AS min_raw,
  MAX(max_raw) AS max_raw
FROM Mythistone.aggregated_character_stats
WHERE spec_id = %s and season = %s
GROUP BY stat
ORDER BY avg_raw DESC
"""


FETCH_STATS_BY_HERO_SQL = """
SELECT run_count, stat, avg_percent, avg_raw, min_raw, max_raw
FROM Mythistone.aggregated_character_stats
WHERE spec_id = %s and season = %s and hero_talent_id = %s
ORDER BY avg_raw DESC
"""


def fetch_stats(connection, cursor, spec_id, season, hero_talent_id=None):
    if hero_talent_id is None:
        rows = fetch_with_retry(connection, cursor, FETCH_STATS_SQL, (spec_id, season))
    else:
        rows = fetch_with_retry(
            connection, cursor, FETCH_STATS_BY_HERO_SQL, (spec_id, season, hero_talent_id)
        )
    if not rows:
        return []
    data = {}
    for row in rows:
        data[row[1]] = {
            "run_count": int(row[0]),
            "avg_percent": float(row[2]) if row[2] else None,
            "avg_raw": float(row[3]),
            "min_raw": float(row[4]),
            "max_raw": float(row[5]),
        }
    return data


INSERT_PULL_ENEMIES_SQL = """
INSERT INTO Mythistone.pull_enemies (`route_key`, `pull_id`, `npc_id`, `count`) VALUES(%s, %s, %s, %s);
"""


def insert_pull_enemies(connection, cursor, route_key, pull_id, npc_id, count):
    """Insert a new enemy to a pull."""
    val = (route_key, pull_id, npc_id, count)
    execute_with_retry(connection, cursor, INSERT_PULL_ENEMIES_SQL, val)
    return cursor.rowcount


INSERT_PULL_SPELLS_SQL = """
INSERT INTO Mythistone.pull_spells (`route_key`, `pull_id`, `spell_id`) VALUES(%s, %s, %s);
"""


def insert_pull_spells(connection, cursor, route_key, pull_id, spell_id):
    """Insert a new spell to a pull."""
    val = (route_key, pull_id, spell_id)
    execute_with_retry(connection, cursor, INSERT_PULL_SPELLS_SQL, val)
    return cursor.rowcount


INSERT_ROUTE_DATA_SQL = """
INSERT IGNORE INTO Mythistone.route_data (`rio_run_id`, `mapping_version`, `enemy_forces`, `timestamp`, `keystone_level`, `duration`, `dungeon_id`, `route_key`) VALUES(%s, %s, %s, %s, %s, %s, %s, %s);
"""


def insert_route_data(
    connection,
    cursor,
    rio_run_id,
    mapping_version,
    enemy_forces,
    timestamp,
    keystone_level,
    duration,
    dungeon_id,
    route_key,
):
    """Insert a new route into the database."""
    val = (
        rio_run_id,
        mapping_version,
        enemy_forces,
        timestamp,
        keystone_level,
        duration,
        dungeon_id,
        route_key,
    )
    execute_with_retry(connection, cursor, INSERT_ROUTE_DATA_SQL, val)
    return cursor.rowcount


INSERT_ROUTE_PULL_SQL = """
INSERT INTO Mythistone.route_pulls (`route_key`) VALUES(%s);
"""


def insert_route_pull(connection, cursor, route_key):
    """Add a new pull to a route"""
    val = (route_key,)
    execute_with_retry(connection, cursor, INSERT_ROUTE_PULL_SQL, val)
    return cursor.lastrowid


INSERT_ROUTE_SPEC_SQL = """
INSERT INTO Mythistone.route_specs (`route_key`, `spec_id`) VALUES(%s, %s);
"""


def insert_route_spec(connection, cursor, route_key, spec_id):
    """Insert a new spec to a route."""
    val = (route_key, spec_id)
    execute_with_retry(connection, cursor, INSERT_ROUTE_SPEC_SQL, val)
    return cursor.rowcount


INSERT_ROUTE_VIDEO_SQL = """
INSERT IGNORE INTO Mythistone.route_videos
  (`route_key`, `video_id`, `rio_run_id`, `video_type`, `video_ref`, `start_seconds`,
   `duration`, `thumbnail_url`, `season_slug`, `created_by_user_id`, `pov_character_name`,
   `pov_realm_slug`, `pov_region`, `pov_character_id`, `pov_persona_id`, `pov_spec_id`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
"""


def _route_video_fields(video):
    """The route_videos columns from video_type on, in column order."""
    return (
        video["video_type"],
        video["video_ref"],
        video.get("start_seconds"),
        video.get("duration"),
        video.get("thumbnail_url"),
        video.get("season_slug"),
        video.get("created_by_user_id"),
        video.get("pov_character_name"),
        video.get("pov_realm_slug"),
        video.get("pov_region"),
        video.get("pov_character_id"),
        video.get("pov_persona_id"),
        video.get("pov_spec_id"),
    )


def insert_route_video(connection, cursor, route_key, video):
    """Insert one POV video row for a route. `video` is the compact dict built by the collector."""
    val = (route_key, video["video_id"], video["rio_run_id"], *_route_video_fields(video))
    execute_with_retry(connection, cursor, INSERT_ROUTE_VIDEO_SQL, val)
    return cursor.rowcount


INSERT_ROUTE_VIDEO_FOR_RUN_SQL = """
INSERT IGNORE INTO Mythistone.route_videos
  (`route_key`, `video_id`, `rio_run_id`, `video_type`, `video_ref`, `start_seconds`,
   `duration`, `thumbnail_url`, `season_slug`, `created_by_user_id`, `pov_character_name`,
   `pov_realm_slug`, `pov_region`, `pov_character_id`, `pov_persona_id`, `pov_spec_id`)
SELECT rd.route_key, %s, rd.rio_run_id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
FROM Mythistone.route_data rd
WHERE rd.route_key = %s AND rd.rio_run_id = %s;
"""


def insert_route_video_for_run(connection, cursor, route_key, video):
    """Insert a POV video for a route that is already stored, only when that route
    belongs to the video's own run. Returns 0 when it does not or the video exists."""
    val = (video["video_id"], *_route_video_fields(video), route_key, video["rio_run_id"])
    execute_with_retry(connection, cursor, INSERT_ROUTE_VIDEO_FOR_RUN_SQL, val)
    return cursor.rowcount


FETCH_ROUTE_VIDEO_IDS_SQL = "SELECT video_id FROM Mythistone.route_videos"


def read_route_video_ids():
    """Every stored raider.io video id. The route poller loads this once at startup
    to spot leaderboard runs whose videos are not stored yet. Uses its own pooled
    connection, like read_aura_run_ids."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        try:
            rows = fetch_with_retry(conn, cursor, FETCH_ROUTE_VIDEO_IDS_SQL)
        finally:
            cursor.close()
        conn.commit()  # release the read's MDL under the pool's autocommit=0 default
        return {int(row[0]) for row in rows}
    finally:
        close_quietly(conn)


INSERT_ROUTE_DEATH_SQL = """
INSERT IGNORE INTO Mythistone.route_deaths
  (`route_key`, `death_seq`, `rio_run_id`, `died_at_ms`) VALUES (%s, %s, %s, %s);
"""


def insert_route_death(connection, cursor, route_key, death_seq, rio_run_id, died_at_ms):
    """Insert one death event (timing only) for the run stored under a route."""
    val = (route_key, death_seq, rio_run_id, died_at_ms)
    execute_with_retry(connection, cursor, INSERT_ROUTE_DEATH_SQL, val)
    return cursor.rowcount


INSERT_ROUTE_ENCOUNTER_SQL = """
INSERT IGNORE INTO Mythistone.route_encounters
  (`route_key`, `ordinal`, `rio_run_id`, `boss_wow_encounter_id`, `boss_encounter_id`,
   `boss_name`, `started_at_ms`, `ended_at_ms`) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
"""


def insert_route_encounter(connection, cursor, route_key, rio_run_id, enc):
    """Insert one boss encounter (timing) for the run stored under a route."""
    val = (
        route_key,
        enc["ordinal"],
        rio_run_id,
        enc.get("boss_wow_encounter_id"),
        enc.get("boss_encounter_id"),
        enc.get("boss_name"),
        enc.get("started_at_ms"),
        enc.get("ended_at_ms"),
    )
    execute_with_retry(connection, cursor, INSERT_ROUTE_ENCOUNTER_SQL, val)
    return cursor.rowcount


INSERT_AURA_RUN_SQL = """
INSERT IGNORE INTO Mythistone.aura_run
  (`rio_run_id`, `season`, `dungeon_id`, `keystone_level`, `timestamp`, `region`)
VALUES (%s, %s, %s, %s, %s, %s);
"""


def insert_aura_run(connection, cursor, rio_run_id, season, dungeon_id, keystone_level, timestamp, region):
    """Insert a run-detail header for consumable collection. Returns rowcount: 0
    means this rio_run_id was already collected, so the caller skips its rosters."""
    val = (rio_run_id, season, dungeon_id, keystone_level, timestamp, region)
    execute_with_retry(connection, cursor, INSERT_AURA_RUN_SQL, val)
    return cursor.rowcount


INSERT_AURA_ROSTER_SQL = """
INSERT IGNORE INTO Mythistone.aura_roster (`rio_run_id`, `roster_index`, `spec_id`, `hero_talent_id`)
VALUES (%s, %s, %s, %s);
"""


def insert_aura_roster_batch(connection, cursor, roster_vals):
    """Batch-insert roster entries. `roster_vals` are
    (rio_run_id, roster_index, spec_id, hero_talent_id) tuples (hero_talent_id from the
    run-detail's talentLoadout.heroSubTreeId; 0 when unknown)."""
    if not roster_vals:
        return
    executemany_with_retry(connection, cursor, INSERT_AURA_ROSTER_SQL, roster_vals)


INSERT_AURA_CONSUMABLE_SQL = """
INSERT IGNORE INTO Mythistone.aura_consumable
  (`rio_run_id`, `roster_index`, `spell_id`)
VALUES (%s, %s, %s);
"""


def insert_aura_consumable_batch(connection, cursor, consumable_vals):
    """Batch-insert consumable aura buff ids only. `consumable_vals` are
    (rio_run_id, roster_index, spell_id) tuples. The spell -> item/category resolution
    happens at build time, not here."""
    if not consumable_vals:
        return
    executemany_with_retry(connection, cursor, INSERT_AURA_CONSUMABLE_SQL, consumable_vals)


FETCH_AURA_RUN_IDS_SQL = "SELECT rio_run_id FROM Mythistone.aura_run"


def read_aura_run_ids():
    """Every raider.io run id whose run-detail has already been collected (the
    aura tables keep 28 days). The route poller loads this once at startup so a
    restart does not fetch all of those run-details again. Uses its own pooled
    connection and returns it before the caller does anything else."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        try:
            rows = fetch_with_retry(conn, cursor, FETCH_AURA_RUN_IDS_SQL)
        finally:
            cursor.close()
        conn.commit()  # release the read's MDL under the pool's autocommit=0 default
        return {int(row[0]) for row in rows}
    finally:
        close_quietly(conn)


UPSERT_INTERESTING_AURA_SQL = """
INSERT INTO Mythistone.interesting_aura
  (`spell_id`, `name`, `icon`, `school`, `has_cooldown`, `first_seen_ts`, `times_seen`)
VALUES (%s, %s, %s, %s, %s, %s, 1)
ON DUPLICATE KEY UPDATE times_seen = times_seen + 1,
  name = COALESCE(VALUES(name), name), icon = COALESCE(VALUES(icon), icon);
"""


def upsert_interesting_aura_batch(connection, cursor, aura_vals):
    """Record every observed aura once (dev dictionary + the raw name/icon the
    build-time resolver name-matches non-food consumables on), bumping times_seen on
    repeats. `aura_vals` are (spell_id, name, icon, school, has_cooldown, first_seen_ts)."""
    if not aura_vals:
        return
    executemany_with_retry(connection, cursor, UPSERT_INTERESTING_AURA_SQL, aura_vals)


FETCH_INTERESTING_AURA_IDS_SQL = "SELECT spell_id FROM Mythistone.interesting_aura;"


def fetch_interesting_aura_ids(connection, cursor):
    """All observed aura spell ids (feeds spells.json name/icon resolution)."""
    rows = fetch_with_retry(connection, cursor, FETCH_INTERESTING_AURA_IDS_SQL, None)
    return [int(r[0]) for r in rows]


# aggregated_consumables is keyed per hero tree (hero_talent_id), so the combined
# view must SUM across trees or a spell used under two trees returns twice and
# double-counts. The BY_HERO twin filters a single tree (PK-unique per spell).
FETCH_CONSUMABLE_COUNT_SQL = """
SELECT ac.spell_id, ia.name, ia.icon, SUM(ac.run_count) AS run_count
FROM Mythistone.aggregated_consumables ac
LEFT JOIN Mythistone.interesting_aura ia ON ia.spell_id = ac.spell_id
WHERE ac.spec_id = %s
  AND ac.season = %s
GROUP BY ac.spell_id, ia.name, ia.icon
ORDER BY run_count DESC
"""

FETCH_CONSUMABLE_COUNT_BY_HERO_SQL = """
SELECT ac.spell_id, ia.name, ia.icon, ac.run_count
FROM Mythistone.aggregated_consumables ac
LEFT JOIN Mythistone.interesting_aura ia ON ia.spell_id = ac.spell_id
WHERE ac.spec_id = %s
  AND ac.season = %s
  AND ac.hero_talent_id = %s
ORDER BY ac.run_count DESC
"""


def fetch_consumable_count(connection, cursor, spec_id, season, hero_talent_id=None):
    """Consumable usage rows (spell_id, name, icon, run_count), most-used first.
    With ``hero_talent_id`` the rows are that hero tree's only; without it they are
    summed across trees (spec-wide). name/icon come from interesting_aura so the
    generator can resolve each buff spell id to its item/category at build time (no
    item id is stored in the DB)."""
    if hero_talent_id is None:
        return fetch_with_retry(connection, cursor, FETCH_CONSUMABLE_COUNT_SQL, (spec_id, season))
    return fetch_with_retry(
        connection, cursor, FETCH_CONSUMABLE_COUNT_BY_HERO_SQL, (spec_id, season, hero_talent_id)
    )


FETCH_ROUTES_MISSING_TELEMETRY_SQL = """
SELECT rd.route_key, rd.rio_run_id
FROM Mythistone.route_data rd
LEFT JOIN Mythistone.route_encounters re ON re.route_key = rd.route_key
WHERE re.route_key IS NULL;
"""


def fetch_routes_missing_telemetry(connection, cursor):
    """Routes with no encounters yet, as (route_key, rio_run_id) tuples.

    Used by the one-time telemetry backfill. Encounters is the marker because every logged run has
    at least one boss encounter, so a route lacking them has not been backfilled; INSERT IGNORE
    makes the backfill idempotent regardless.
    """
    rows = fetch_with_retry(connection, cursor, FETCH_ROUTES_MISSING_TELEMETRY_SQL, None)
    return [(r[0], int(r[1])) for r in rows]


def fetch_route_specs_map(connection, cursor):
    """
    Return dict: { route_key: [spec_id, ...], ... }
    """
    sql = "SELECT route_key, spec_id FROM Mythistone.route_specs;"
    rows = fetch_with_retry(connection, cursor, sql, None)
    out = {}
    for r in rows:
        rk = r[0]
        sid = int(r[1])
        out.setdefault(rk, []).append(sid)
    for rk in out:
        out[rk] = sorted(out[rk])
    return out


def fetch_route_npcs_map(connection, cursor):
    """
    Return dict: { route_key: [npc_id, ...], ... }
    Aggregates NPCs across pulls for each route.
    """
    sql = """
    SELECT route_key, npc_id, SUM(count) as total_count
    FROM Mythistone.pull_enemies
    GROUP BY route_key, npc_id;
    """
    rows = fetch_with_retry(connection, cursor, sql, None)
    out = {}
    for r in rows:
        rk = r[0]
        npc = int(r[1])
        out.setdefault(rk, []).append(npc)
    # unique + sorted
    return {rk: sorted(list(set(v))) for rk, v in out.items()}


def fetch_route_spells_map(connection, cursor):
    """
    Return dict: { route_key: [spell_id, ...], ... }
    """
    sql = "SELECT route_key, spell_id FROM Mythistone.pull_spells;"
    rows = fetch_with_retry(connection, cursor, sql, None)
    out = {}
    for r in rows:
        rk = r[0]
        sid = int(r[1])
        out.setdefault(rk, []).append(sid)
    return {rk: sorted(list(set(v))) for rk, v in out.items()}


FETCH_ROUTE_VIDEOS_MAP_SQL = """
SELECT route_key, video_type, video_ref, start_seconds, pov_spec_id, pov_character_name
FROM Mythistone.route_videos
ORDER BY route_key, video_id;
"""


def fetch_route_videos_map(connection, cursor):
    """Return dict: { route_key: [ {video_type, video_ref, start_seconds, pov_spec,
    pov_character_name}, ... ] }. Lets a route accordion flag that a POV VOD exists
    and link out to it. commonUtils.fetch_route_videos enriches each with watch_url."""
    rows = fetch_with_retry(connection, cursor, FETCH_ROUTE_VIDEOS_MAP_SQL, None)
    out = {}
    for r in rows:
        # Cursor-agnostic: the dungeon generator uses a dict cursor, others tuple.
        if isinstance(r, dict):
            rk, vt, vr, ss, ps, pcn = (
                r["route_key"], r["video_type"], r["video_ref"],
                r["start_seconds"], r["pov_spec_id"], r["pov_character_name"],
            )
        else:
            rk, vt, vr, ss, ps, pcn = r[0], r[1], r[2], r[3], r[4], r[5]
        out.setdefault(rk, []).append({
            "video_type": vt,
            "video_ref": vr,
            "start_seconds": int(ss) if ss is not None else None,
            "pov_spec": int(ps) if ps is not None else None,
            "pov_character_name": pcn,
        })
    return out


def fetch_comp_routes(
    connection, cursor, recent_only_days=None, min_level=0, limit=None
):
    """
    Build compRoutes-style dict directly from DB.
    Returns: { "specA,specB": { route_key, run_id, dungeon, level, duration, timestamp, specs, npcs, spells, enemy_forces }, ... }
    This function raises on DB errors (caller should catch).
    """
    # We need a large group_concat_max_len for the signature
    try:
        cursor.execute("SET SESSION group_concat_max_len = 1000000;")
    except Exception:
        pass

    # base SELECT with new duplicate aggregation logic
    sql = """
    WITH PullEnemies AS (
        SELECT 
            route_key, 
            pull_id, 
            GROUP_CONCAT(CONCAT(npc_id, ':', count) ORDER BY npc_id ASC SEPARATOR ',') AS enemies
        FROM Mythistone.pull_enemies
        GROUP BY route_key, pull_id
    ),
    PullSpells AS (
        SELECT 
            route_key, 
            pull_id, 
            GROUP_CONCAT(spell_id ORDER BY spell_id ASC SEPARATOR ',') AS spells
        FROM Mythistone.pull_spells
        GROUP BY route_key, pull_id
    ),
    RouteSignatures AS (
        SELECT 
            rp.route_key,
            GROUP_CONCAT(
                CONCAT('{E:', COALESCE(pe.enemies, ''), '}{S:', COALESCE(ps.spells, ''), '}') 
                ORDER BY rp.pull_id ASC 
                SEPARATOR ' | '
            ) AS route_signature
        FROM Mythistone.route_pulls rp
        LEFT JOIN PullEnemies pe ON rp.route_key = pe.route_key AND rp.pull_id = pe.pull_id
        LEFT JOIN PullSpells ps ON rp.route_key = ps.route_key AND rp.pull_id = ps.pull_id
        GROUP BY rp.route_key
    )
    """
    
    # We will inject the standard WHERE clauses into the CTE below to pre-filter
    where_clauses = []
    params = []

    if min_level and int(min_level) > 0:
        where_clauses.append("rd_base.keystone_level >= %s")
        params.append(int(min_level))

    if recent_only_days:
        where_clauses.append(
            "rd_base.timestamp >= CAST(UNIX_TIMESTAMP(NOW() - INTERVAL %s DAY) AS UNSIGNED)"
        )
        params.append(int(recent_only_days))
    where_clauses.append("rd_base.duration <= dd.upgrade_1_duration")

    where_sql = ""
    if where_clauses:
        where_sql = " WHERE " + " AND ".join(where_clauses)
        
    sql += f"""
    , RouteSpecCounts AS (
        SELECT route_key, COUNT(*) AS spec_count
        FROM Mythistone.route_specs
        GROUP BY route_key
    )
    , RankedRoutes AS (
        SELECT
            rs.route_signature,
            rs.route_key,
            rd_base.rio_run_id as run_id,
            rd_base.enemy_forces,
            rd_base.timestamp,
            rd_base.keystone_level,
            rd_base.duration,
            rd_base.dungeon_id,
            COUNT(rs.route_key) OVER (PARTITION BY rs.route_signature) as usage_count,
            ROW_NUMBER() OVER (PARTITION BY rs.route_signature ORDER BY rd_base.keystone_level DESC, rd_base.duration ASC, rd_base.timestamp DESC) as rn,
            FIRST_VALUE(rd_base.route_key) OVER (
                PARTITION BY rs.route_signature
                ORDER BY (COALESCE(rsc.spec_count, 0) > 0) DESC, rd_base.keystone_level DESC, rd_base.duration ASC, rd_base.route_key ASC
                ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
            ) as specs_route_key
        FROM RouteSignatures rs
        JOIN Mythistone.route_data rd_base ON rs.route_key = rd_base.route_key
        JOIN Mythistone.dungeon_data dd ON dd.dungeon_id = rd_base.dungeon_id
        LEFT JOIN RouteSpecCounts rsc ON rsc.route_key = rd_base.route_key
        {where_sql}
    )
    SELECT
        route_key,
        run_id,
        enemy_forces,
        timestamp,
        keystone_level,
        duration,
        dungeon_id,
        usage_count,
        specs_route_key
    FROM RankedRoutes
    WHERE rn = 1
    ORDER BY usage_count DESC, keystone_level DESC, duration ASC, timestamp DESC
    """
    
    if limit:
        sql += f" LIMIT {int(limit)}"
        
    sql += ";"
    
    rows = fetch_with_retry(connection, cursor, sql, tuple(params) if params else None)

    route_specs_map = fetch_route_specs_map(connection, cursor)
    route_npcs_map = fetch_route_npcs_map(connection, cursor)
    route_spells_map = fetch_route_spells_map(connection, cursor)

    out = {}
    # We'll create a unique key per route based on sorted spec list (same pattern as compRoutes)
    for row in rows:
        route_key = row[0]
        rio_run_id = row[1]
        enemy_forces = int(row[2]) if row[2] is not None else None
        timestamp = int(row[3]) if row[3] is not None else None
        keystone_level = int(row[4]) if row[4] is not None else None
        duration = int(row[5]) if row[5] is not None else None
        dungeon_id = str(row[6]) if row[6] is not None else None
        usage_count = int(row[7]) if len(row) > 7 and row[7] is not None else 1
        # The route_key whose comp represents this physical route: the winner's own
        # key when its run logged a comp, otherwise a signature-sibling's key that did.
        specs_route_key = row[8] if len(row) > 8 and row[8] is not None else route_key

        specs = route_specs_map.get(route_key) or route_specs_map.get(
            specs_route_key, []
        )
        spec_key = ",".join(str(s) for s in sorted(specs)) if specs else "unknown"

        # Instead of just spec_key, we want each route to stand on its own in the list.
        # But out is a dict. Let's use route_key as the unique dictionary key
        out[route_key] = {
            "route_key": route_key,
            "run_id": int(rio_run_id) if rio_run_id is not None else None,
            "dungeon": dungeon_id,
            "level": keystone_level,
            "duration": duration,
            "timestamp": timestamp,
            "specs": specs,
            "npcs": route_npcs_map.get(route_key, []),
            "spells": route_spells_map.get(route_key, []),
            "enemy_forces": enemy_forces,
            "usage_count": usage_count,
        }
    return out


def fetch_comp_vods(connection, cursor, recent_only_days=None, min_level=0, limit=None):
    """Build the VOD-finder dataset: one entry per POV video, carrying the route's
    comp/spells/npcs (so the shared finder can filter on them) plus the video's own
    fields. Keyed `route_key_video_id` so each POV stands on its own row, mirroring
    the compRoutes shape consumed by assets/js/finder-worker.js."""
    where_clauses = []
    params = []
    if min_level and int(min_level) > 0:
        where_clauses.append("rd.keystone_level >= %s")
        params.append(int(min_level))
    if recent_only_days:
        where_clauses.append(
            "rd.timestamp >= CAST(UNIX_TIMESTAMP(NOW() - INTERVAL %s DAY) AS UNSIGNED)"
        )
        params.append(int(recent_only_days))
    where_clauses.append("rd.duration <= dd.upgrade_1_duration")
    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sql = f"""
    SELECT rv.route_key, rv.video_id, rv.rio_run_id, rv.video_type, rv.video_ref,
           rv.start_seconds, rv.pov_spec_id, rv.pov_character_name,
           rd.dungeon_id, rd.keystone_level, rd.duration, rd.timestamp,
           {STREAMER_KEY_EXPR} AS streamer_key, rv.pov_character_id
    FROM Mythistone.route_videos rv
    JOIN Mythistone.route_data rd ON rd.route_key = rv.route_key
    JOIN Mythistone.dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
    {where_sql}
    ORDER BY rd.keystone_level DESC, rd.timestamp DESC, rd.duration ASC
    """
    if limit:
        sql += f" LIMIT {int(limit)}"
    sql += ";"

    rows = fetch_with_retry(connection, cursor, sql, tuple(params) if params else None)

    route_specs_map = fetch_route_specs_map(connection, cursor)
    route_npcs_map = fetch_route_npcs_map(connection, cursor)
    route_spells_map = fetch_route_spells_map(connection, cursor)

    out = {}
    for row in rows:
        route_key = row[0]
        video_id = int(row[1]) if row[1] is not None else None
        out[f"{route_key}_{video_id}"] = {
            "route_key": route_key,
            "video_id": video_id,
            "run_id": int(row[2]) if row[2] is not None else None,
            "video_type": row[3],
            "video_ref": row[4],
            "start_seconds": int(row[5]) if row[5] is not None else None,
            "pov_spec": int(row[6]) if row[6] is not None else None,
            "pov_character_name": row[7],
            "dungeon": str(row[8]) if row[8] is not None else None,
            "level": int(row[9]) if row[9] is not None else None,
            "duration": int(row[10]) if row[10] is not None else None,
            "timestamp": int(row[11]) if row[11] is not None else None,
            "streamer_key": row[12],
            "pov_character_id": int(row[13]) if row[13] is not None else None,
            "specs": route_specs_map.get(route_key, []),
            "npcs": route_npcs_map.get(route_key, []),
            "spells": route_spells_map.get(route_key, []),
        }
    return out


# A streamer is a raider.io persona (the POV player, alts grouped). A video with no
# persona falls back to 'c<character_id>' so the two id spaces never collide.
STREAMER_KEY_EXPR = (
    "COALESCE(CAST(rv.pov_persona_id AS CHAR), CONCAT('c', rv.pov_character_id))"
)

# Same timed-run filter as fetch_comp_vods, so every candidate's VODs are the ones
# the VOD pages actually render.
_TIMED_VIDEOS_SQL = f"""
  SELECT {STREAMER_KEY_EXPR} AS streamer_key, rv.video_type, rv.video_ref,
         rv.pov_character_id, rv.pov_character_name, rv.pov_realm_slug, rv.pov_region
  FROM Mythistone.route_videos rv
  JOIN Mythistone.route_data rd ON rd.route_key = rv.route_key
  JOIN Mythistone.dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
  WHERE rd.duration <= dd.upgrade_1_duration
"""

FETCH_STREAMER_VIDEOS_SQL = f"""
SELECT s.streamer_key, s.video_type, s.video_ref, s.pov_character_id,
       s.pov_character_name, s.pov_realm_slug, s.pov_region
FROM ({_TIMED_VIDEOS_SQL}) s
JOIN (
  SELECT t.streamer_key FROM ({_TIMED_VIDEOS_SQL}) t
  WHERE t.streamer_key IS NOT NULL
  GROUP BY t.streamer_key
  HAVING COUNT(*) >= %s
) q ON q.streamer_key = s.streamer_key;
"""


def fetch_streamer_candidates(connection, cursor, min_vods):
    """Personas with at least `min_vods` POV videos: {streamer_key: {"videos":
    [(video_type, video_ref), ...], "characters": {character_id: {name, realm_slug,
    region, vods}}}}. Shared by fetchStreamerProfiles.py and the VOD generator so
    both agree on who gets a streamer page."""
    rows = fetch_with_retry(connection, cursor, FETCH_STREAMER_VIDEOS_SQL, (int(min_vods),))
    out = {}
    for key, vtype, vref, char_id, name, realm, region in rows:
        s = out.setdefault(key, {"videos": [], "characters": {}})
        s["videos"].append((vtype, vref))
        if char_id is None:
            continue
        c = s["characters"].setdefault(int(char_id), {
            "name": name, "realm_slug": realm, "region": region, "vods": 0,
        })
        c["vods"] += 1
    return out


FETCH_VIDEO_CHANNELS_SQL = """
SELECT video_type, video_ref, channel_id, status FROM Mythistone.video_channels;
"""


def fetch_video_channels(connection, cursor):
    """{(video_type, video_ref): (channel_id, status)} for every resolved video."""
    rows = fetch_with_retry(connection, cursor, FETCH_VIDEO_CHANNELS_SQL, None)
    return {(r[0], r[1]): (r[2], r[3]) for r in rows}


UPSERT_VIDEO_CHANNEL_SQL = """
INSERT INTO Mythistone.video_channels (video_type, video_ref, channel_id, status)
VALUES (%s, %s, %s, %s)
ON DUPLICATE KEY UPDATE channel_id = VALUES(channel_id), status = VALUES(status),
  resolved_at = CURRENT_TIMESTAMP;
"""


def upsert_video_channels(connection, cursor, rows):
    """rows: [(video_type, video_ref, channel_id | None, 'ok' | 'gone')]."""
    if rows:
        executemany_with_retry(connection, cursor, UPSERT_VIDEO_CHANNEL_SQL, rows)


FETCH_FRESH_STREAMER_CHANNEL_IDS_SQL = """
SELECT platform, channel_id FROM Mythistone.streamer_channels
WHERE fetched_at >= NOW() - INTERVAL %s DAY;
"""


def fetch_fresh_streamer_channel_ids(connection, cursor, max_age_days):
    """{(platform, channel_id)} fetched within `max_age_days`; older rows get refreshed."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_FRESH_STREAMER_CHANNEL_IDS_SQL, (int(max_age_days),)
    )
    return {(r[0], r[1]) for r in rows}


UPSERT_STREAMER_CHANNEL_SQL = """
INSERT INTO Mythistone.streamer_channels
  (platform, channel_id, login, display_name, avatar_url, description)
VALUES (%s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE login = VALUES(login), display_name = VALUES(display_name),
  avatar_url = VALUES(avatar_url), description = VALUES(description),
  fetched_at = CURRENT_TIMESTAMP;
"""


def upsert_streamer_channels(connection, cursor, rows):
    """rows: [(platform, channel_id, login, display_name, avatar_url, description)]."""
    if rows:
        executemany_with_retry(connection, cursor, UPSERT_STREAMER_CHANNEL_SQL, rows)


FETCH_STREAMER_CHANNELS_SQL = """
SELECT platform, channel_id, login, display_name, avatar_url, description
FROM Mythistone.streamer_channels;
"""


def fetch_streamer_channels(connection, cursor):
    """{(platform, channel_id): {login, display_name, avatar_url, description}}."""
    rows = fetch_with_retry(connection, cursor, FETCH_STREAMER_CHANNELS_SQL, None)
    return {
        (r[0], r[1]): {
            "login": r[2], "display_name": r[3], "avatar_url": r[4], "description": r[5],
        }
        for r in rows
    }


UPSERT_POV_CHARACTER_PROFILE_SQL = """
INSERT INTO Mythistone.pov_character_profiles
  (pov_character_id, region, realm_slug, name, class_name, active_spec_name, score,
   thumbnail_url, profile_url, details)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE region = VALUES(region), realm_slug = VALUES(realm_slug),
  name = VALUES(name), class_name = VALUES(class_name),
  active_spec_name = VALUES(active_spec_name), score = VALUES(score),
  thumbnail_url = VALUES(thumbnail_url), profile_url = VALUES(profile_url),
  details = VALUES(details), fetched_at = CURRENT_TIMESTAMP;
"""


def upsert_pov_character_profiles(connection, cursor, rows):
    """rows: [(character_id, region, realm_slug, name, class_name, active_spec_name,
    score, thumbnail_url, profile_url, details_dict)]."""
    if rows:
        rows = [(*r[:9], json.dumps(r[9], separators=(",", ":"))) for r in rows]
        executemany_with_retry(connection, cursor, UPSERT_POV_CHARACTER_PROFILE_SQL, rows)


FETCH_FRESH_POV_CHARACTER_IDS_SQL = """
SELECT pov_character_id FROM Mythistone.pov_character_profiles
WHERE fetched_at >= NOW() - INTERVAL %s HOUR;
"""


def fetch_fresh_pov_character_ids(connection, cursor, max_age_hours):
    """{pov_character_id} whose profile was fetched within `max_age_hours`."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_FRESH_POV_CHARACTER_IDS_SQL, (int(max_age_hours),)
    )
    return {r[0] for r in rows}


FETCH_POV_CHARACTER_PROFILES_SQL = """
SELECT pov_character_id, region, realm_slug, name, class_name, active_spec_name, score,
       thumbnail_url, profile_url, details
FROM Mythistone.pov_character_profiles;
"""


def fetch_pov_character_profiles(connection, cursor):
    """{character_id: {region, realm_slug, name, class_name, active_spec_name, score,
    thumbnail_url, profile_url, details}}."""
    rows = fetch_with_retry(connection, cursor, FETCH_POV_CHARACTER_PROFILES_SQL, None)
    return {
        int(r[0]): {
            "region": r[1], "realm_slug": r[2], "name": r[3], "class_name": r[4],
            "active_spec_name": r[5], "score": float(r[6]) if r[6] is not None else None,
            "thumbnail_url": r[7], "profile_url": r[8],
            "details": json.loads(r[9]) if r[9] else None,
        }
        for r in rows
    }


FETCH_DISTINCT_SPELL_IDS_SQL = """
SELECT DISTINCT ps.spell_id from Mythistone.pull_spells ps
"""


def fetch_distinct_spell_ids(connection, cursor):
    """
    Fetch all distinct spell IDs recorded in pull_spells.
    Returns list of int spell IDs (may be empty).
    """
    rows = fetch_with_retry(connection, cursor, FETCH_DISTINCT_SPELL_IDS_SQL, None)
    if not rows:
        return []
    return [int(r[0]) for r in rows if r and r[0] is not None]


FETCH_DISTINCT_NPC_IDS_SQL = """
SELECT DISTINCT pe.npc_id from Mythistone.pull_enemies pe
"""


def fetch_distinct_npc_ids(connection, cursor):
    """
    Fetch all distinct NPC IDs recorded in pull_enemies.
    Returns list of int NPC IDs (may be empty).
    """
    rows = fetch_with_retry(connection, cursor, FETCH_DISTINCT_NPC_IDS_SQL, None)
    if not rows:
        return []
    return [int(r[0]) for r in rows if r and r[0] is not None]


FETCH_DISTINCT_NPC_IDS_FOR_DUNGEON_SQL = """
SELECT DISTINCT pe.npc_id from Mythistone.pull_enemies pe
join Mythistone.route_pulls rp on rp.pull_id = pe.pull_id 
join Mythistone.route_data rd on rd.route_key = rp.route_key 
WHERE rd.dungeon_id = %s
"""


def fetch_distinct_npc_ids_for_dungeon(connection, cursor, dungeon_id):
    """
    Fetch all distinct NPC IDs recorded in pull_enemies for a specific dungeon.
    Returns list of int NPC IDs (may be empty).
    """
    rows = fetch_with_retry(
        connection, cursor, FETCH_DISTINCT_NPC_IDS_FOR_DUNGEON_SQL, (dungeon_id,)
    )
    if not rows:
        return []
    return [int(r[0]) for r in rows if r and r[0] is not None]


FETCH_TOP_ROUTES_FOR_SPEC_SQL = """
WITH filtered AS (
  SELECT rd.*
  FROM route_data rd
  JOIN route_specs rs_filter
    ON rd.route_key = rs_filter.route_key
    AND rs_filter.spec_id = %s
  JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
  WHERE rd.timestamp >= (UNIX_TIMESTAMP() - 4*7*24*3600)
    AND rd.duration <= dd.upgrade_1_duration
),
ranked AS (
  SELECT
    f.*,
    ROW_NUMBER() OVER (
      PARTITION BY dungeon_id
      ORDER BY keystone_level DESC, duration ASC, timestamp DESC
    ) AS rn
  FROM filtered f
)
SELECT
  r.dungeon_id,
  ANY_VALUE(r.route_key)                   AS route_key,
  ANY_VALUE(r.rio_run_id)                  AS rio_run_id,
  ANY_VALUE(r.mapping_version)             AS mapping_version,
  ANY_VALUE(r.enemy_forces)                AS enemy_forces,
  ANY_VALUE(r.keystone_level)              AS highest_key,
  ANY_VALUE(r.duration)                    AS duration,
  ANY_VALUE(r.timestamp)                   AS timestamp,
  GROUP_CONCAT(rs.spec_id ORDER BY rs.id SEPARATOR ',') AS comps_csv
FROM ranked r
JOIN route_specs rs
  ON rs.route_key = r.route_key
WHERE r.rn = 1
GROUP BY r.dungeon_id;

"""


def fetch_top_routes_for_spec(connection, cursor, spec_id):
    rows = fetch_with_retry(
        connection, cursor, FETCH_TOP_ROUTES_FOR_SPEC_SQL, (spec_id,)
    )
    routes = {}
    for row in rows:
        routes[row[0]] = {
            "route_key": row[1],
            "run_id": row[2],
            "mapping_version": row[3],
            "enemy_forces": row[4],
            "highest_key": row[5],
            "duration": row[6],
            "timestamp": row[7],
            "specs": row[8].split(","),
        }

    return routes

# One POV video per dungeon whose point-of-view character plays this spec. Same
# per-dungeon window/ranking shape as FETCH_TOP_ROUTES_FOR_SPEC_SQL so the spec
# page can render the VOD modal with the identical accordion idiom.
FETCH_TOP_VODS_FOR_SPEC_SQL = """
WITH filtered AS (
  SELECT rv.route_key, rv.rio_run_id, rv.video_type, rv.video_ref, rv.start_seconds,
         rv.pov_character_name, rv.pov_region, rv.pov_realm_slug, rv.pov_spec_id,
         rd.dungeon_id, rd.keystone_level, rd.duration AS run_duration, rd.timestamp
  FROM route_videos rv
  JOIN route_data rd ON rd.route_key = rv.route_key
  JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
  WHERE rv.pov_spec_id = %s
    AND rd.timestamp >= (UNIX_TIMESTAMP() - 4*7*24*3600)
    AND rd.duration <= dd.upgrade_1_duration
),
ranked AS (
  SELECT f.*, ROW_NUMBER() OVER (
    PARTITION BY dungeon_id
    ORDER BY keystone_level DESC, timestamp DESC, run_duration ASC
  ) AS rn
  FROM filtered f
)
SELECT dungeon_id, route_key, rio_run_id, keystone_level, run_duration, timestamp,
       video_type, video_ref, start_seconds,
       pov_character_name, pov_region, pov_realm_slug, pov_spec_id
FROM ranked WHERE rn = 1;
"""


def fetch_top_vods_for_spec(connection, cursor, spec_id, specs_map):
    """``specs_map`` is fetch_route_specs_map's result, the same for every spec."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_TOP_VODS_FOR_SPEC_SQL, (spec_id,)
    )
    vods = {}
    for row in rows:
        vods[row[0]] = {
            "route_key": row[1],
            "run_id": row[2],
            "highest_key": row[3],
            "duration": row[4],
            "timestamp": row[5],
            "video_type": row[6],
            "video_ref": row[7],
            "start_seconds": row[8],
            "pov_character_name": row[9],
            "pov_region": row[10],
            "pov_realm_slug": row[11],
            "pov_spec_id": row[12],
        }

    # Attach the run's team comp so the VOD accordion can show it alongside the POV.
    for v in vods.values():
        v["specs"] = specs_map.get(v["route_key"], [])

    return vods

FETCH_DUNGEON_TOP_SPECS_SQL = """
SELECT spec_id, run_count as total_runs
FROM Mythistone.aggregated_dungeon_specs
WHERE dungeon_id = %s AND season = %s
ORDER BY run_count DESC
LIMIT 5;
"""

def fetch_dungeon_top_specs(connection, cursor, dungeon_id: str, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_DUNGEON_TOP_SPECS_SQL,
        (dungeon_id, season)
    )

FETCH_DUNGEON_SPECS_RATIO_SQL = """
SELECT 
    ds.spec_id,
    ds.run_count as local_runs,
    gs.run_count as global_runs,
    ds.max_keystone_level as highest_key,
    ds.timed_runs as timed_runs,
    ds.depleted_runs as depleted_runs
FROM Mythistone.aggregated_dungeon_specs ds
JOIN Mythistone.aggregated_dungeon_global_specs gs 
  ON ds.spec_id = gs.spec_id AND ds.season = gs.season
WHERE ds.dungeon_id = %s AND ds.season = %s
"""

def fetch_dungeon_specs_ratio(connection, cursor, dungeon_id: str, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_DUNGEON_SPECS_RATIO_SQL,
        (dungeon_id, season)
    )

FETCH_DUNGEON_TOTALS_SQL = """
SELECT SUM(run_count) as total
FROM Mythistone.aggregated_dungeon_specs
WHERE dungeon_id = %s AND season = %s
"""

def fetch_dungeon_totals(connection, cursor, dungeon_id: str, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_DUNGEON_TOTALS_SQL,
        (dungeon_id, season)
    )

FETCH_GLOBAL_TOTALS_SQL = """
SELECT SUM(run_count) as total
FROM Mythistone.aggregated_dungeon_global_specs
WHERE season = %s
"""

def fetch_global_totals(connection, cursor, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_GLOBAL_TOTALS_SQL,
        (season,)
    )

FETCH_GLOBAL_TOP_COMPS_SQL = """
SELECT comp, SUM(timed_runs + depleted_runs) as comp_count
FROM Mythistone.aggregated_dungeon_comps
WHERE season = %s
GROUP BY comp
ORDER BY comp_count DESC
LIMIT 5
"""

def fetch_global_top_comps(connection, cursor, season: int):
    cursor.execute(
        FETCH_GLOBAL_TOP_COMPS_SQL,
        (season,),
    )
    return cursor.fetchall()

FETCH_SPEC_TOP_COMPS_SQL = """
SELECT 
    comp, 
    SUM(timed_runs + depleted_runs) as comp_count,
    MAX(keystone_level) as highest_key,
    ROUND((SUM(timed_runs) / SUM(timed_runs + depleted_runs)) * 100) as win_rate
FROM Mythistone.aggregated_dungeon_comps
WHERE season = %s AND FIND_IN_SET(%s, comp) > 0
GROUP BY comp
ORDER BY comp_count DESC
LIMIT 5
"""

def fetch_spec_top_comps(connection, cursor, spec_id: str, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_SPEC_TOP_COMPS_SQL,
        (season, str(spec_id))
    )

FETCH_DUNGEON_TOP_COMPS_SQL = """
SELECT 
    comp, 
    SUM(timed_runs + depleted_runs) as comp_count,
    MAX(keystone_level) as highest_key,
    ROUND((SUM(timed_runs) / SUM(timed_runs + depleted_runs)) * 100) as win_rate
FROM Mythistone.aggregated_dungeon_comps
WHERE dungeon_id = %s AND season = %s
GROUP BY comp
ORDER BY comp_count DESC
LIMIT 5;
"""

def fetch_dungeon_top_comps(connection, cursor, dungeon_id: str, season: int):
    return fetch_with_retry(
        connection,
        cursor,
        FETCH_DUNGEON_TOP_COMPS_SQL,
        (dungeon_id, season)
    )

FETCH_ALL_COMPS_SQL = """
SELECT dungeon_id, keystone_level, comp, timed_runs, depleted_runs
FROM Mythistone.aggregated_dungeon_comps
WHERE season = %s
"""

def fetch_all_comps(connection, cursor, season: int):
    """Every aggregated_dungeon_comps row of a season: (dungeon_id,
    keystone_level, comp, timed_runs, depleted_runs).

    This is the largest read of a page build and four generators need it
    (snapshotTrends, comps, spec and dungeon pages). When MYTHISTONE_COMPS_CACHE
    names a file, the first caller writes the rows there and the later ones read
    them back instead of pulling the table over the network again. buildPages.yml
    sets it for the job; unset (local runs, the bot) always queries. Cached rows
    come back as tuples whatever the cursor type; every consumer indexes by
    position or handles both shapes.
    """
    cache_path = os.environ.get("MYTHISTONE_COMPS_CACHE")
    if cache_path and os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("season") == int(season):
            return [tuple(row) for row in cached["rows"]]

    rows = fetch_with_retry(
        connection,
        cursor,
        FETCH_ALL_COMPS_SQL,
        (season,)
    )
    if cache_path:
        plain = [
            [row["dungeon_id"], int(row["keystone_level"]), row["comp"],
             int(row["timed_runs"] or 0), int(row["depleted_runs"] or 0)]
            if isinstance(row, dict)
            else [row[0], int(row[1]), row[2], int(row[3] or 0), int(row[4] or 0)]
            for row in rows
        ]
        os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
        tmp_path = f"{cache_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"season": int(season), "rows": plain}, f, separators=(",", ":"))
        os.replace(tmp_path, cache_path)
    return rows


def fetch_spec_top_comps_all(connection, cursor, season: int):
    """Season-wide replacement for calling fetch_spec_top_comps once per spec:
    the per-spec query's FIND_IN_SET filter can't use an index, so 40 calls
    mean 40 full scans of aggregated_dungeon_comps. One scan + Python
    aggregation yields every spec's top 5 at once.

    Returns {spec_id (str): [(comp, comp_count, highest_key, win_rate), ...]}
    with rows shaped exactly like FETCH_SPEC_TOP_COMPS_SQL's output.
    """
    rows = fetch_all_comps(connection, cursor, season)
    per_comp = {}  # comp -> [timed, total, highest_key]
    for row in rows:
        if isinstance(row, dict):
            comp = row["comp"]
            level = int(row["keystone_level"])
            timed = int(row["timed_runs"] or 0)
            depleted = int(row["depleted_runs"] or 0)
        else:
            comp = row[2]
            level = int(row[1])
            timed = int(row[3] or 0)
            depleted = int(row[4] or 0)
        agg = per_comp.get(comp)
        if agg is None:
            per_comp[comp] = [timed, timed + depleted, level]
        else:
            agg[0] += timed
            agg[1] += timed + depleted
            agg[2] = max(agg[2], level)

    by_spec = {}
    for comp, (timed, total, highest_key) in per_comp.items():
        # matches SQL ROUND() (half away from zero) rather than Python's
        # banker's rounding
        win_rate = int(timed / total * 100 + 0.5) if total else 0
        entry = (comp, total, highest_key, win_rate)
        for spec in comp.split(","):
            by_spec.setdefault(spec.strip(), []).append(entry)

    for spec, comps in by_spec.items():
        comps.sort(key=lambda c: c[1], reverse=True)
        del comps[5:]
    return by_spec

FETCH_DUNGEON_TOP_ROUTES_SQL = """
WITH DungeonRoutes AS (
    -- the dungeon's timed routes; every later CTE starts here so none of them
    -- aggregates the pulls of the other dungeons
    SELECT rd.route_key
    FROM Mythistone.route_data rd
    JOIN Mythistone.dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
    WHERE rd.dungeon_id = %s
      AND rd.duration <= dd.upgrade_1_duration
),
PullEnemies AS (
    SELECT
        pe.route_key,
        pe.pull_id,
        GROUP_CONCAT(CONCAT(pe.npc_id, ':', pe.count) ORDER BY pe.npc_id ASC SEPARATOR ',') AS enemies
    FROM DungeonRoutes dr
    JOIN Mythistone.pull_enemies pe ON pe.route_key = dr.route_key
    GROUP BY pe.route_key, pe.pull_id
),
PullSpells AS (
    SELECT
        ps.route_key,
        ps.pull_id,
        GROUP_CONCAT(ps.spell_id ORDER BY ps.spell_id ASC SEPARATOR ',') AS spells
    FROM DungeonRoutes dr
    JOIN Mythistone.pull_spells ps ON ps.route_key = dr.route_key
    GROUP BY ps.route_key, ps.pull_id
),
RouteSignatures AS (
    SELECT
        rp.route_key,
        GROUP_CONCAT(
            CONCAT('{E:', COALESCE(pe.enemies, ''), '}{S:', COALESCE(ps.spells, ''), '}')
            ORDER BY rp.pull_id ASC
            SEPARATOR ' | '
        ) AS route_signature
    FROM DungeonRoutes dr
    JOIN Mythistone.route_pulls rp ON rp.route_key = dr.route_key
    LEFT JOIN PullEnemies pe ON rp.route_key = pe.route_key AND rp.pull_id = pe.pull_id
    LEFT JOIN PullSpells ps ON rp.route_key = ps.route_key AND rp.pull_id = ps.pull_id
    GROUP BY rp.route_key
),
RankedRoutes AS (
    SELECT
        rs.route_signature,
        rs.route_key,
        rd.rio_run_id as run_id,
        rd.enemy_forces,
        rd.timestamp,
        rd.keystone_level,
        rd.duration,
        rd.dungeon_id,
        COUNT(rs.route_key) OVER (PARTITION BY rs.route_signature) as usage_count,
        ROW_NUMBER() OVER (PARTITION BY rs.route_signature ORDER BY rd.keystone_level DESC, rd.duration ASC, rd.timestamp DESC) as rn
    FROM RouteSignatures rs
    JOIN Mythistone.route_data rd ON rs.route_key = rd.route_key
)
SELECT
    route_key,
    enemy_forces,
    keystone_level,
    duration, 
    timestamp, 
    run_id,
    usage_count
FROM RankedRoutes
WHERE rn = 1
ORDER BY usage_count DESC, keystone_level DESC, duration ASC, timestamp DESC
LIMIT 5;
"""

FETCH_ROUTE_SPECS_SQL = """
SELECT spec_id FROM Mythistone.route_specs WHERE route_key = %s;
"""

def fetch_dungeon_top_routes(connection, cursor, dungeon_id: str):
    routes_rows = fetch_with_retry(
        connection,
        cursor,
        FETCH_DUNGEON_TOP_ROUTES_SQL,
        (dungeon_id,)
    )
    if not routes_rows:
        return []

    # one IN() round trip for all routes' specs instead of one query per route
    top_routes = [dict(r) for r in routes_rows]
    route_keys = [r['route_key'] for r in top_routes]
    placeholders = ", ".join(["%s"] * len(route_keys))
    specs_rows = fetch_with_retry(
        connection,
        cursor,
        f"SELECT route_key, spec_id FROM Mythistone.route_specs WHERE route_key IN ({placeholders});",
        tuple(route_keys),
    )
    specs_by_route = {}
    for s in specs_rows or []:
        key, spec = (s['route_key'], s['spec_id']) if isinstance(s, dict) else (s[0], s[1])
        specs_by_route.setdefault(key, []).append(spec)
    for r_dict in top_routes:
        r_dict['specs'] = specs_by_route.get(r_dict['route_key'], [])

    return top_routes

# A dungeon's record run resolved through the nightly aggregated_dungeon_record_runs
# pick (sp_agg_season_runs). Column order matches the FETCH_DUNGEON_*_RUN_SQL live
# scans below, which each sort all of the dungeon's runs and stay as the fallback.
FETCH_DUNGEON_RECORD_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM aggregated_dungeon_record_runs ar
JOIN runs r               ON r.run_id = ar.run_id
LEFT JOIN run_members rm  ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE ar.season = %s AND ar.dungeon_id = %s AND ar.record = %s
ORDER BY rm.member;
"""


def _fetch_dungeon_record_run_rows(connection, cursor, dungeon_id, season, record, live_sql):
    return _fetch_runs_rollup_with_fallback(
        connection, cursor, FETCH_DUNGEON_RECORD_RUN_SQL, live_sql,
        (season, dungeon_id, record), fallback_params=(dungeon_id, season),
    )


FETCH_DUNGEON_SHORTEST_KEY_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT run_id FROM runs WHERE dungeon_id = %s AND season = %s AND duration > 0 ORDER BY duration ASC, run_id ASC LIMIT 1
)
ORDER BY rm.member;
"""

def fetch_dungeon_shortest_run(connection, cursor, dungeon_id: str, season: int):
    return _fetch_dungeon_record_run_rows(
        connection, cursor, dungeon_id, season, "shortest", FETCH_DUNGEON_SHORTEST_KEY_RUN_SQL)

FETCH_DUNGEON_LONGEST_KEY_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT run_id FROM runs WHERE dungeon_id = %s AND season = %s ORDER BY duration DESC, run_id ASC LIMIT 1
)
ORDER BY rm.member;
"""

def fetch_dungeon_longest_run(connection, cursor, dungeon_id: str, season: int):
    return _fetch_dungeon_record_run_rows(
        connection, cursor, dungeon_id, season, "longest", FETCH_DUNGEON_LONGEST_KEY_RUN_SQL)

FETCH_DUNGEON_MAX_KEY_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT run_id FROM runs WHERE dungeon_id = %s AND season = %s ORDER BY keystone_level DESC, duration ASC, run_id ASC LIMIT 1
)
ORDER BY rm.member;
"""

def fetch_dungeon_max_key_run(connection, cursor, dungeon_id: str, season: int):
    return _fetch_dungeon_record_run_rows(
        connection, cursor, dungeon_id, season, "highest", FETCH_DUNGEON_MAX_KEY_RUN_SQL)

FETCH_DUNGEON_CLOSEST_CALL_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT r2.run_id
    FROM runs r2
    JOIN dungeon_data dd ON dd.dungeon_id = r2.dungeon_id
    WHERE r2.dungeon_id = %s AND r2.season = %s AND r2.duration > 0
      AND dd.upgrade_1_duration IS NOT NULL
      AND r2.duration <= dd.upgrade_1_duration
    ORDER BY (dd.upgrade_1_duration - r2.duration) ASC, r2.run_id ASC
    LIMIT 1
)
ORDER BY rm.member;
"""

def fetch_dungeon_closest_call_run(connection, cursor, dungeon_id: str, season: int):
    return _fetch_dungeon_record_run_rows(
        connection, cursor, dungeon_id, season, "closest", FETCH_DUNGEON_CLOSEST_CALL_RUN_SQL)

FETCH_DUNGEON_FASTEST_TOP_LEVELS_RUN_SQL = """
SELECT r.dungeon_id, r.keystone_level, r.duration, r.timestamp, r.faction, r.run_id, r.region, r.season, rm.member, m.spec_id
FROM runs r
LEFT JOIN run_members rm ON rm.run_id = r.run_id
LEFT JOIN members m       ON m.member = rm.member
WHERE r.run_id = (
    SELECT r2.run_id
    FROM runs r2
    WHERE r2.dungeon_id = %s AND r2.season = %s AND r2.duration > 0
      AND r2.keystone_level >= (
          SELECT MIN(t.kl) FROM (
              SELECT DISTINCT keystone_level AS kl
              FROM runs
              WHERE dungeon_id = %s AND season = %s
              ORDER BY kl DESC
              LIMIT 3
          ) AS t
      )
    ORDER BY r2.duration ASC, r2.run_id ASC
    LIMIT 1
)
ORDER BY rm.member;
"""

def fetch_dungeon_fastest_top_levels_run(connection, cursor, dungeon_id: str, season: int):
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_FASTEST_TOP_LEVELS_RUN_SQL, (dungeon_id, season, dungeon_id, season))

FETCH_DUNGEON_LUST_TIMELINE_SQL = """
WITH PullSigs AS (
    SELECT 
        rp.route_key,
        rp.pull_id,
        GROUP_CONCAT(CONCAT(pe.npc_id, ':', pe.count) ORDER BY pe.npc_id ASC SEPARATOR ',') as pull_sig,
        EXISTS (
            SELECT 1 FROM pull_spells ps
            WHERE ps.route_key = rp.route_key AND ps.pull_id = rp.pull_id
            AND ps.spell_id IN (SELECT spell_id FROM bloodlust_spells)
        ) as lusted,
        MAX(rd.keystone_level) as keystone_level
    FROM route_data rd
    JOIN route_pulls rp ON rd.route_key = rp.route_key
    JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
    JOIN pull_enemies pe ON rp.pull_id = pe.pull_id AND rp.route_key = pe.route_key
    WHERE rd.dungeon_id = %s
    AND rd.duration <= dd.upgrade_1_duration
    AND EXISTS (
        SELECT 1 FROM pull_spells ps_lust 
        WHERE ps_lust.route_key = rd.route_key 
        AND ps_lust.spell_id IN (SELECT spell_id FROM bloodlust_spells)
    )
    GROUP BY rp.route_key, rp.pull_id
)
SELECT 
    pull_sig as top_npcs,
    COUNT(*) as total_pulls_at_index,
    SUM(lusted) as lust_count,
    (SUM(lusted) / COUNT(*)) * 100 AS lust_percentage,
    MAX(CASE WHEN lusted = 1 THEN keystone_level ELSE NULL END) AS max_key_lusted,
    MAX(CASE WHEN lusted = 0 THEN keystone_level ELSE NULL END) AS max_key_not_lusted
FROM PullSigs
GROUP BY pull_sig
HAVING SUM(lusted) > 0
ORDER BY lust_count DESC
LIMIT 20
"""

def fetch_dungeon_lust_timeline(connection, cursor, dungeon_id: str):
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_LUST_TIMELINE_SQL, (dungeon_id,))

FETCH_BLOODLUST_SPELL_IDS_SQL = """
SELECT spell_id FROM bloodlust_spells ORDER BY spell_id;
"""

def fetch_bloodlust_spell_ids(connection, cursor):
    """The spell ids the lust queries above filter on, for the dungeon page's
    keystone.guru heatmap link (includePlayerSpellIds)."""
    rows = fetch_with_retry(connection, cursor, FETCH_BLOODLUST_SPELL_IDS_SQL)
    return [int(row["spell_id"] if isinstance(row, dict) else row[0]) for row in rows]

FETCH_DUNGEON_SKIP_RATES_SQL = """
SELECT 
    ansr.npc_id,
    ansr.total_encounters,
    ansr.total_routes,
    (ansr.total_encounters / ansr.total_routes) * 100 AS inclusion_percentage,
    (SELECT MAX(rd.keystone_level) FROM route_data rd JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id JOIN pull_enemies pe ON rd.route_key = pe.route_key WHERE rd.dungeon_id = ansr.dungeon_id AND pe.npc_id = ansr.npc_id AND rd.duration <= dd.upgrade_1_duration) as max_key_played,
    (SELECT MAX(rd.keystone_level) FROM route_data rd JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id WHERE rd.dungeon_id = ansr.dungeon_id AND rd.duration <= dd.upgrade_1_duration AND NOT EXISTS (SELECT 1 FROM pull_enemies pe WHERE pe.route_key = rd.route_key AND pe.npc_id = ansr.npc_id)) as max_key_skipped
FROM aggregated_npc_skip_rates ansr
WHERE ansr.dungeon_id = %s AND ansr.total_routes > 0 AND ansr.total_encounters < ansr.total_routes
ORDER BY inclusion_percentage ASC
LIMIT 50
"""

def fetch_dungeon_skip_rates(connection, cursor, dungeon_id: str, season: int = None):
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_SKIP_RATES_SQL, (dungeon_id,))

FETCH_DUNGEON_ROUTE_ENCOUNTERS_SQL = """
SELECT rd.route_key, rd.keystone_level, rd.duration,
       re.ordinal, re.boss_encounter_id, re.boss_name, re.started_at_ms, re.ended_at_ms
FROM route_data rd
JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
JOIN route_encounters re ON re.route_key = rd.route_key
WHERE rd.dungeon_id = %s
  AND rd.duration <= dd.upgrade_1_duration
  AND re.started_at_ms IS NOT NULL AND re.ended_at_ms IS NOT NULL
ORDER BY rd.route_key, re.started_at_ms
"""

def fetch_dungeon_route_encounters(connection, cursor, dungeon_id: str):
    """Per-route boss timings (one row per boss) of timed routes, for the dungeon page's pacing card."""
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_ROUTE_ENCOUNTERS_SQL, (dungeon_id,))

FETCH_DUNGEON_ROUTE_DEATHS_SQL = """
SELECT rdt.route_key, rdt.died_at_ms
FROM route_deaths rdt
JOIN route_data rd ON rd.route_key = rdt.route_key
JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
WHERE rd.dungeon_id = %s
  AND rd.duration <= dd.upgrade_1_duration
  AND EXISTS (SELECT 1 FROM route_encounters re WHERE re.route_key = rdt.route_key)
"""

def fetch_dungeon_route_deaths(connection, cursor, dungeon_id: str):
    """Death timings of the dungeon's timed routes that have boss timings to place them against."""
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_ROUTE_DEATHS_SQL, (dungeon_id,))

FETCH_DUNGEON_ROUTE_PULL_LUST_SQL = """
SELECT rp.route_key, rp.pull_id,
       GROUP_CONCAT(DISTINCT pe.npc_id) AS npc_ids,
       MAX(ps.spell_id IS NOT NULL) AS lusted
FROM route_pulls rp
JOIN route_data rd ON rd.route_key = rp.route_key
JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
LEFT JOIN pull_enemies pe ON pe.route_key = rp.route_key AND pe.pull_id = rp.pull_id
LEFT JOIN pull_spells ps ON ps.route_key = rp.route_key AND ps.pull_id = rp.pull_id
     AND ps.spell_id IN (SELECT spell_id FROM bloodlust_spells)
WHERE rd.dungeon_id = %s
  AND rd.duration <= dd.upgrade_1_duration
  AND EXISTS (SELECT 1 FROM route_encounters re WHERE re.route_key = rp.route_key)
GROUP BY rp.route_key, rp.pull_id
ORDER BY rp.route_key, rp.pull_id
"""

def fetch_dungeon_route_pull_lust(connection, cursor, dungeon_id: str):
    """Per-pull boss npcs and Bloodlust flag of timed routes with encounter logs, for the pacing
    card's lust icons. pull_id is AUTO_INCREMENT, so its order is the pull order."""
    return fetch_with_retry(connection, cursor, FETCH_DUNGEON_ROUTE_PULL_LUST_SQL, (dungeon_id,))

FETCH_EXAMPLE_SKIP_ROUTE_SQL = """
SELECT rd.rio_run_id, rd.route_key, rd.keystone_level
FROM route_data rd
JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
WHERE rd.dungeon_id = %s
  AND rd.duration <= dd.upgrade_1_duration
  AND rd.route_key NOT IN (
      SELECT route_key FROM pull_enemies WHERE npc_id = %s
  )
ORDER BY rd.keystone_level DESC, rd.timestamp DESC
LIMIT 1
"""

def fetch_example_skip_route(connection, cursor, dungeon_id: str, npc_id: int):
    return fetch_with_retry(connection, cursor, FETCH_EXAMPLE_SKIP_ROUTE_SQL, (dungeon_id, npc_id))


# same statement as FETCH_EXAMPLE_SKIP_ROUTE_SQL plus an npc marker column, so
# one UNION ALL round trip can answer for every skipped NPC at once
FETCH_EXAMPLE_SKIP_ROUTE_ARM_SQL = """(
SELECT c.skip_npc_id, c.rio_run_id, c.route_key, c.keystone_level
FROM (
    SELECT %s AS skip_npc_id, rd.rio_run_id, rd.route_key, rd.keystone_level, rd.timestamp,
           EXISTS(SELECT 1 FROM route_videos rv WHERE rv.route_key = rd.route_key) AS has_vod,
           MAX(rd.keystone_level) OVER () AS kmax
    FROM route_data rd
    JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
    WHERE rd.dungeon_id = %s
      AND rd.duration <= dd.upgrade_1_duration
      AND rd.route_key NOT IN (
          SELECT route_key FROM pull_enemies WHERE npc_id = %s
      )
) c
ORDER BY (c.has_vod = 1 AND c.keystone_level >= c.kmax - 1) DESC,
         c.keystone_level DESC, c.timestamp DESC
LIMIT 1
)"""


def fetch_example_skip_routes(connection, cursor, dungeon_id: str, npc_ids):
    """Batched fetch_example_skip_route: one round trip for all NPCs.
    Returns {npc_id: row} with rows shaped like the single-NPC query's."""
    npc_ids = list(npc_ids)
    if not npc_ids:
        return {}
    sql = "\nUNION ALL\n".join([FETCH_EXAMPLE_SKIP_ROUTE_ARM_SQL] * len(npc_ids))
    params = []
    for npc_id in npc_ids:
        params.extend((npc_id, dungeon_id, npc_id))
    rows = fetch_with_retry(connection, cursor, sql, tuple(params))
    out = {}
    for row in rows or []:
        if isinstance(row, dict):
            out[row["skip_npc_id"]] = {
                k: v for k, v in row.items() if k != "skip_npc_id"
            }
        else:
            out[row[0]] = row[1:]
    return out


FETCH_EXAMPLE_LUST_ROUTE_SQL = """
WITH matching_pull AS (
    SELECT
        rp.route_key,
        rp.pull_id,
        rd.keystone_level,
        EXISTS(SELECT 1 FROM route_videos rv WHERE rv.route_key = rp.route_key) AS has_vod
    FROM route_data rd
    JOIN route_pulls rp ON rd.route_key = rp.route_key
    JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
    JOIN pull_enemies pe ON rp.pull_id = pe.pull_id AND rp.route_key = pe.route_key
    WHERE rd.dungeon_id = %s
    AND rd.duration <= dd.upgrade_1_duration
    AND EXISTS (
        SELECT 1 FROM pull_spells ps
        WHERE ps.route_key = rp.route_key AND ps.pull_id = rp.pull_id
        AND ps.spell_id IN (SELECT spell_id FROM bloodlust_spells)
    )
    GROUP BY rp.route_key, rp.pull_id, rd.keystone_level
    HAVING GROUP_CONCAT(CONCAT(pe.npc_id, ':', pe.count) ORDER BY pe.npc_id ASC SEPARATOR ',') = %s
),
target_pull AS (
    SELECT route_key, pull_id, keystone_level, has_vod,
           MAX(keystone_level) OVER () AS kmax
    FROM matching_pull
    ORDER BY (has_vod = 1 AND keystone_level >= kmax - 1) DESC, keystone_level DESC
    LIMIT 1
)
SELECT
    rd.rio_run_id,
    rd.route_key,
    rd.keystone_level,
    (SELECT COUNT(*) FROM route_pulls rp2 WHERE rp2.route_key = tp.route_key AND rp2.pull_id <= tp.pull_id) as pull_number
FROM target_pull tp
JOIN route_data rd ON rd.route_key = tp.route_key;
"""

def fetch_example_lust_route(connection, cursor, dungeon_id: str, pull_sig: str):
    return fetch_with_retry(connection, cursor, FETCH_EXAMPLE_LUST_ROUTE_SQL, (dungeon_id, pull_sig))


# FETCH_EXAMPLE_LUST_ROUTE_SQL with the CTE inlined as a derived table (WITH
# isn't allowed inside a parenthesized UNION ALL arm) plus a signature marker
# column, so one round trip can answer for every lust pull at once
FETCH_EXAMPLE_LUST_ROUTE_ARM_SQL = """(
SELECT
    %s AS lust_sig,
    rd.rio_run_id,
    rd.route_key,
    rd.keystone_level,
    (SELECT COUNT(*) FROM route_pulls rp2 WHERE rp2.route_key = tp.route_key AND rp2.pull_id <= tp.pull_id) as pull_number
FROM (
    SELECT route_key, pull_id, keystone_level, has_vod,
           MAX(keystone_level) OVER () AS kmax
    FROM (
        SELECT
            rp.route_key,
            rp.pull_id,
            rd.keystone_level,
            EXISTS(SELECT 1 FROM route_videos rv WHERE rv.route_key = rp.route_key) AS has_vod
        FROM route_data rd
        JOIN route_pulls rp ON rd.route_key = rp.route_key
        JOIN dungeon_data dd ON dd.dungeon_id = rd.dungeon_id
        JOIN pull_enemies pe ON rp.pull_id = pe.pull_id AND rp.route_key = pe.route_key
        WHERE rd.dungeon_id = %s
        AND rd.duration <= dd.upgrade_1_duration
        AND EXISTS (
            SELECT 1 FROM pull_spells ps
            WHERE ps.route_key = rp.route_key AND ps.pull_id = rp.pull_id
            AND ps.spell_id IN (SELECT spell_id FROM bloodlust_spells)
        )
        GROUP BY rp.route_key, rp.pull_id, rd.keystone_level
        HAVING GROUP_CONCAT(CONCAT(pe.npc_id, ':', pe.count) ORDER BY pe.npc_id ASC SEPARATOR ',') = %s
    ) mp
    ORDER BY (has_vod = 1 AND keystone_level >= kmax - 1) DESC, keystone_level DESC
    LIMIT 1
) tp
JOIN route_data rd ON rd.route_key = tp.route_key
)"""


def fetch_example_lust_routes(connection, cursor, dungeon_id: str, pull_sigs):
    """Batched fetch_example_lust_route: one round trip for all pull
    signatures. Returns {pull_sig: row} with rows shaped like the
    single-signature query's."""
    pull_sigs = list(pull_sigs)
    if not pull_sigs:
        return {}
    sql = "\nUNION ALL\n".join([FETCH_EXAMPLE_LUST_ROUTE_ARM_SQL] * len(pull_sigs))
    params = []
    for sig in pull_sigs:
        params.extend((sig, dungeon_id, sig))
    rows = fetch_with_retry(connection, cursor, sql, tuple(params))
    out = {}
    for row in rows or []:
        if isinstance(row, dict):
            out[row["lust_sig"]] = {k: v for k, v in row.items() if k != "lust_sig"}
        else:
            out[row[0]] = row[1:]
    return out



# -- Top player verified loadouts: SQL + helpers ---------------------------------

DELETE_TOP_PLAYER_META_SQL = """
DELETE FROM `Mythistone`.`top_player_loadouts`
WHERE `spec_id` = %s AND `rank` = %s AND `map_challenge_mode_id` = %s
"""

DELETE_TOP_PLAYER_RANK_SQL = """
DELETE FROM `Mythistone`.`top_player_loadouts`
WHERE `spec_id` = %s AND `rank` = %s
"""

INSERT_TOP_PLAYER_META_SQL = """
INSERT INTO `Mythistone`.`top_player_loadouts`
(`spec_id`, `season`, `rank`, `map_challenge_mode_id`, `region`, `character_id`, `character_name`, `realm`, `loadout_key`, `loadout_updated_at`, `keystone_level`, `loadout_text`, `score`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

INSERT_TOP_PLAYER_ITEMS_SQL = """
INSERT INTO `Mythistone`.`top_player_loadout_items`
(`spec_id`, `season`, `rank`, `map_challenge_mode_id`, `slot`, `item_id`, `item_level`, `bonus_ids`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""

INSERT_TOP_PLAYER_GEMS_SQL = """
INSERT INTO `Mythistone`.`top_player_loadout_gems`
(`spec_id`, `season`, `rank`, `map_challenge_mode_id`, `gem_item_id`, `usage_count`)
VALUES (%s, %s, %s, %s, %s, %s)
"""

INSERT_TOP_PLAYER_ENCHANTS_SQL = """
INSERT INTO `Mythistone`.`top_player_loadout_enchants`
(`spec_id`, `season`, `rank`, `map_challenge_mode_id`, `slot_group`, `enchantment_id`)
VALUES (%s, %s, %s, %s, %s, %s)
"""

INSERT_TOP_PLAYER_TALENTS_SQL = """
INSERT INTO `Mythistone`.`top_player_loadout_talents`
(`spec_id`, `season`, `rank`, `map_challenge_mode_id`, `node_id`, `node_rank`, `entry_id`, `spell_id`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""

FETCH_TOP_PLAYER_META_SQL = """
SELECT `spec_id`, `season`, `rank`, `map_challenge_mode_id`, `region`, `character_id`, `character_name`, `realm`, `loadout_key`, `loadout_updated_at`, `keystone_level`
FROM `Mythistone`.`top_player_loadouts`
WHERE `spec_id` = %s AND `rank` = %s AND `map_challenge_mode_id` = %s
ORDER BY `season` DESC
LIMIT 1
"""


def delete_top_player_rank(connection, cursor, spec_id, rank):
    """Delete every top-player meta row for a (spec_id, rank), all dungeons
    (cascades to the child item/gem/enchant/talent tables). `rank` is a per-run
    collection ordinal whose occupant changes between runs, so the collector wipes
    the whole slot before re-inserting to keep each rank a single coherent player."""
    execute_with_retry(connection, cursor, DELETE_TOP_PLAYER_RANK_SQL, (spec_id, rank))
    return cursor.rowcount


def delete_top_player_meta(connection, cursor, spec_id, rank, map_challenge_mode_id):
    """Delete the top-player meta row (cascades to child tables).

    Note: `season` was removed from the primary key; this function deletes by
    the new unique key (spec_id, rank, map_challenge_mode_id)."""
    params = (spec_id, rank, map_challenge_mode_id)
    # Debugging: print SQL + params to help diagnose syntax errors
    try:
        print(f"DEBUG delete_top_player_meta executing SQL: {DELETE_TOP_PLAYER_META_SQL.strip()} params={params!r}")
        execute_with_retry(connection, cursor, DELETE_TOP_PLAYER_META_SQL, params)
        return cursor.rowcount
    except Exception as err:
        # Print detailed debug info and re-raise
        try:
            stmt = getattr(cursor, "statement", None)
        except Exception:
            stmt = None
        print("ERROR in delete_top_player_meta:")
        print("SQL:", DELETE_TOP_PLAYER_META_SQL)
        print("params:", params)
        if stmt:
            print("cursor.statement:", stmt)
        raise


def insert_top_player_meta(
    connection,
    cursor,
    spec_id,
    season,
    rank,
    map_challenge_mode_id,
    region=None,
    character_id=None,
    character_name=None,
    realm=None,
    loadout_key=None,
    loadout_updated_at=None,
    keystone_level=None,
    loadout_text=None,
    score=None,
):
    """Insert a top-player meta row.

    ``loadout_key`` is the synthetic collector option token (``logged-mplus__<id>``);
    ``loadout_text`` is the real Blizzard v2 export string the player used in game
    (NULL when raider.io did not expose one). ``score`` is the raider.io spec
    mythic+ score for that ranked player (same across the player's per-dungeon
    rows), used by the top-50 average-score performance metric."""
    val = (
        spec_id,
        season,
        rank,
        map_challenge_mode_id,
        region,
        character_id,
        character_name,
        realm,
        loadout_key,
        loadout_updated_at,
        keystone_level,
        loadout_text,
        score,
    )
    execute_with_retry(connection, cursor, INSERT_TOP_PLAYER_META_SQL, val)
    return cursor.lastrowid


def insert_top_player_items_batch(connection, cursor, rows):
    """
    Bulk insert item rows for a top-player loadout.
    Each row should be a tuple matching the INSERT_TOP_PLAYER_ITEMS_SQL params.
    """
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_TOP_PLAYER_ITEMS_SQL, rows)
    return cursor.lastrowid


def insert_top_player_gems_batch(connection, cursor, rows):
    """Bulk insert gem/socket rows for a top-player loadout."""
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_TOP_PLAYER_GEMS_SQL, rows)
    return cursor.lastrowid


def insert_top_player_enchants_batch(connection, cursor, rows):
    """Bulk insert enchantment rows for a top-player loadout."""
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_TOP_PLAYER_ENCHANTS_SQL, rows)
    return cursor.lastrowid


def insert_top_player_talents_batch(connection, cursor, rows):
    """Bulk insert talent node rows for a top-player loadout."""
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_TOP_PLAYER_TALENTS_SQL, rows)
    return cursor.lastrowid


def fetch_top_player_meta(connection, cursor, spec_id, rank, map_challenge_mode_id):
    """Fetch a single top-player meta row as a dict, or None if not found.

    Since `season` is no longer part of the unique key, this returns the
    most-recent (`season` DESC) row for the given (spec_id, rank, map_challenge_mode_id).
    """
    params = (spec_id, rank, map_challenge_mode_id)
    rows = fetch_with_retry(connection, cursor, FETCH_TOP_PLAYER_META_SQL, params)
    if not rows:
        return None
    row = rows[0]
    # row may be tuple or dict depending on cursor type
    if isinstance(row, dict):
        return {
            "spec_id": int(row.get("spec_id")),
            "season": int(row.get("season")),
            "rank": int(row.get("rank")),
            "map_challenge_mode_id": int(row.get("map_challenge_mode_id")) if row.get("map_challenge_mode_id") else None,
            "region": row.get("region"),
            "character_id": int(row.get("character_id")) if row.get("character_id") else None,
            "character_name": row.get("character_name"),
            "realm": row.get("realm"),
            "loadout_key": row.get("loadout_key"),
            "loadout_updated_at": row.get("loadout_updated_at"),
            "keystone_level": int(row.get("keystone_level")) if row.get("keystone_level") else None,
        }
    else:
        return {
            "spec_id": int(row[0]),
            "season": int(row[1]),
            "rank": int(row[2]),
            "map_challenge_mode_id": int(row[3]) if row[3] is not None else None,
            "region": row[4],
            "character_id": int(row[5]) if row[5] is not None else None,
            "character_name": row[6],
            "realm": row[7],
            "loadout_key": row[8],
            "loadout_updated_at": row[9],
            "keystone_level": int(row[10]) if row[10] is not None else None,
        }


# Fetch the top-player loadouts of the top N ranked players (meta + child rows)
def fetch_top50_loadouts(connection, cursor, spec_id, season, limit=50):
    """Return the verified loadouts of the top `limit` players for spec/season.

    `limit` bounds ranked PLAYERS, not rows: the collector stores one verified
    loadout per dungeon per ranked player, so the result holds up to
    `limit` * (dungeons in the season) entries. Bounding by rows instead would
    only reach the first handful of players and leave every per-dungeon
    statistic derived from this data on a sample of a few loadouts.

    Each returned entry is a dict with keys:
      - meta: dict (spec_id, season, rank, map_challenge_mode_id, region, character_id, character_name, realm, loadout_key, loadout_updated_at, keystone_level, loadout_text)
      - items: list of { slot, item_id, item_level, bonus_ids }
      - gems: list of { gem_item_id, usage_count }
      - enchants: list of { slot_group, enchantment_id }
      - talents: list of { node_id, node_rank, entry_id, spell_id }

    This helper performs a small number of queries (1 meta + 4 child queries).
    """
    FETCH_TOP50_META_SQL = """
    SELECT `spec_id`, `season`, `rank`, `map_challenge_mode_id`, `region`, `character_id`, `character_name`, `realm`, `loadout_key`, `loadout_updated_at`, `keystone_level`, `loadout_text`
    FROM `Mythistone`.`top_player_loadouts`
    WHERE `spec_id` = %s AND `season` = %s AND `rank` <= %s
    ORDER BY `rank` ASC, `map_challenge_mode_id` ASC
    """

    # No early return without metas: prefetch()'s dry run needs the child
    # statements below as well.
    params = (spec_id, season, limit)
    rows = fetch_with_retry(connection, cursor, FETCH_TOP50_META_SQL, params)

    metas = []
    for row in rows:
        if isinstance(row, dict):
            rank = int(row.get("rank"))
            map_id = int(row.get("map_challenge_mode_id")) if row.get("map_challenge_mode_id") is not None else None
            meta = {
                "spec_id": int(row.get("spec_id")),
                "season": int(row.get("season")),
                "rank": rank,
                "map_challenge_mode_id": map_id,
                "region": row.get("region"),
                "character_id": int(row.get("character_id")) if row.get("character_id") else None,
                "character_name": row.get("character_name"),
                "realm": row.get("realm"),
                "loadout_key": row.get("loadout_key"),
                "loadout_updated_at": row.get("loadout_updated_at"),
                "keystone_level": int(row.get("keystone_level")) if row.get("keystone_level") else None,
                "loadout_text": row.get("loadout_text"),
            }
        else:
            rank = int(row[2])
            map_id = int(row[3]) if row[3] is not None else None
            meta = {
                "spec_id": int(row[0]),
                "season": int(row[1]),
                "rank": rank,
                "map_challenge_mode_id": map_id,
                "region": row[4],
                "character_id": int(row[5]) if row[5] is not None else None,
                "character_name": row[6],
                "realm": row[7],
                "loadout_key": row[8],
                "loadout_updated_at": row[9],
                "keystone_level": int(row[10]) if row[10] is not None else None,
                "loadout_text": row[11],
            }
        metas.append(meta)

    # build a mapping key -> meta dict
    meta_map = {f"{m['rank']}|{m['map_challenge_mode_id']}": {**m, "items": [], "gems": [], "enchants": [], "talents": []} for m in metas}

    # Child rows: one query per table over the same rank window as the meta
    # query. `map_challenge_mode_id` is NOT NULL in all four child tables and
    # they are FK-bound to the meta table, so the rank window selects exactly
    # the rows belonging to the metas fetched above.
    def _child_rows(table, columns):
        """Yield (meta_key, {column: value}) for one child table."""
        col_sql = ", ".join(f"`{c}`" for c in columns)
        sql = f"""
        SELECT `rank`, `map_challenge_mode_id`, {col_sql}
        FROM `Mythistone`.`{table}`
        WHERE `spec_id` = %s AND `season` = %s AND `rank` <= %s
        ORDER BY `rank`
        """
        for row in fetch_with_retry(connection, cursor, sql, (spec_id, season, limit)) or []:
            if isinstance(row, dict):
                key = f"{int(row['rank'])}|{int(row['map_challenge_mode_id'])}"
                values = {c: row.get(c) for c in columns}
            else:
                key = f"{int(row[0])}|{int(row[1])}"
                values = dict(zip(columns, row[2:]))
            # rows whose meta was filtered out (e.g. stale season) are dropped
            if key in meta_map:
                yield key, values

    def _int_or_none(value):
        return int(value) if value is not None else None

    # ITEMS
    for key, v in _child_rows(
        "top_player_loadout_items", ("slot", "item_id", "item_level", "bonus_ids")
    ):
        meta_map[key]["items"].append({
            "slot": v["slot"],
            "item_id": int(v["item_id"]),
            "item_level": _int_or_none(v["item_level"]),
            "bonus_ids": v["bonus_ids"],
        })

    # GEMS
    for key, v in _child_rows("top_player_loadout_gems", ("gem_item_id", "usage_count")):
        meta_map[key]["gems"].append({
            "gem_item_id": int(v["gem_item_id"]),
            "usage_count": int(v["usage_count"]),
        })

    # ENCHANTS
    for key, v in _child_rows(
        "top_player_loadout_enchants", ("slot_group", "enchantment_id")
    ):
        meta_map[key]["enchants"].append({
            "slot_group": v["slot_group"],
            "enchantment_id": int(v["enchantment_id"]),
        })

    # TALENTS
    for key, v in _child_rows(
        "top_player_loadout_talents", ("node_id", "node_rank", "entry_id", "spell_id")
    ):
        meta_map[key]["talents"].append({
            "node_id": int(v["node_id"]),
            "node_rank": int(v["node_rank"]),
            "entry_id": _int_or_none(v["entry_id"]),
            "spell_id": _int_or_none(v["spell_id"]),
        })

    # Return ordered list corresponding to metas
    out = []
    for m in metas:
        key = f"{m['rank']}|{m['map_challenge_mode_id']}"
        out.append(meta_map.get(key, m))
    return out

# ---------------------------------------------------------------------------
# SimulationCraft "best item per slot" (simc BiS) helpers
# ---------------------------------------------------------------------------

DELETE_SIMC_BIS_META_SQL = """
DELETE FROM `Mythistone`.`simc_bis_meta`
WHERE `spec_id` = %s AND `season` = %s
"""

INSERT_SIMC_BIS_META_SQL = """
INSERT INTO `Mythistone`.`simc_bis_meta`
(`spec_id`, `season`, `simc_version`, `baseline_dps`, `iterations`, `target_error`, `tier_config`, `updated_at`,
 `inputs_at`, `run_signature`, `revalidate_set`, `hero_talent_id`, `talent_code`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

TOUCH_SIMC_BIS_META_SQL = """
INSERT INTO `Mythistone`.`simc_bis_meta` (`spec_id`, `season`, `updated_at`)
VALUES (%s, %s, %s)
ON DUPLICATE KEY UPDATE `updated_at` = VALUES(`updated_at`)
"""

FETCH_SIMC_BIS_COMPLETED_SQL = """
SELECT `run_signature`, `revalidate_set`, `inputs_at`, `talent_code`
FROM `Mythistone`.`simc_bis_meta`
WHERE `spec_id` = %s AND `season` = %s AND `baseline_dps` IS NOT NULL
"""

INSERT_SIMC_BIS_ITEMS_SQL = """
INSERT INTO `Mythistone`.`simc_bis_items`
(`spec_id`, `season`, `slot`, `rank`, `item_id`, `bonus_list`, `ilevel`, `dps`, `dps_pct_gain`, `is_set_piece`, `item_set_id`, `enchant_id`, `gem_ids`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

FETCH_SIMC_BIS_ITEMS_SQL = """
SELECT i.`slot`, i.`rank`, i.`item_id`, i.`bonus_list`, i.`ilevel`, i.`dps`, i.`dps_pct_gain`,
       i.`is_set_piece`, i.`item_set_id`, i.`enchant_id`, i.`gem_ids`, m.`inputs_at`
FROM `Mythistone`.`simc_bis_items` i
JOIN `Mythistone`.`simc_bis_meta` m ON m.`spec_id` = i.`spec_id` AND m.`season` = i.`season`
WHERE i.`spec_id` = %s AND i.`season` = %s
ORDER BY i.`slot`, i.`rank`
"""

FETCH_SIMC_BIS_ITEMS_FRESH_SQL = """
SELECT i.`slot`, i.`rank`, i.`item_id`, i.`bonus_list`, i.`ilevel`, i.`dps`, i.`dps_pct_gain`,
       i.`is_set_piece`, i.`item_set_id`, i.`enchant_id`, i.`gem_ids`, m.`inputs_at`
FROM `Mythistone`.`simc_bis_items` i
JOIN `Mythistone`.`simc_bis_meta` m ON m.`spec_id` = i.`spec_id` AND m.`season` = i.`season`
WHERE i.`spec_id` = %s AND i.`season` = %s AND m.`inputs_at` >= %s
ORDER BY i.`slot`, i.`rank`
"""

INSERT_SIMC_BIS_CHOICES_SQL = """
INSERT INTO `Mythistone`.`simc_bis_choices`
(`spec_id`, `season`, `category`, `hero_talent_id`, `rank`, `choice`, `dps`, `dps_pct_gain`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""

FETCH_SIMC_BIS_CHOICES_SQL = """
SELECT c.`category`, c.`hero_talent_id`, c.`rank`, c.`choice`, c.`dps`, c.`dps_pct_gain`,
       m.`inputs_at`, m.`hero_talent_id` AS `sim_hero_talent_id`
FROM `Mythistone`.`simc_bis_choices` c
JOIN `Mythistone`.`simc_bis_meta` m ON m.`spec_id` = c.`spec_id` AND m.`season` = c.`season`
WHERE c.`spec_id` = %s AND c.`season` = %s AND m.`inputs_at` >= %s
ORDER BY c.`category`, c.`hero_talent_id`, c.`rank`
"""

FETCH_SIMC_BIS_TALENT_CODE_SQL = """
SELECT `talent_code`
FROM `Mythistone`.`simc_bis_meta`
WHERE `spec_id` = %s AND `season` = %s AND `talent_code` IS NOT NULL
"""

FETCH_SIMC_BIS_UPDATED_AT_SQL = """
SELECT `updated_at`
FROM `Mythistone`.`simc_bis_meta`
WHERE `spec_id` = %s AND `season` = %s
"""


def delete_simc_bis(connection, cursor, spec_id, season):
    """Delete the simc BiS meta row for a spec/season (cascades to simc_bis_items)."""
    params = (spec_id, season)
    execute_with_retry(connection, cursor, DELETE_SIMC_BIS_META_SQL, params)
    return cursor.rowcount


def insert_simc_bis_meta(
    connection,
    cursor,
    spec_id,
    season,
    simc_version=None,
    baseline_dps=None,
    iterations=None,
    target_error=None,
    tier_config=None,
    updated_at=None,
    inputs_at=None,
    run_signature=None,
    revalidate_set=None,
    hero_talent_id=None,
    talent_code=None,
):
    """Insert a simc BiS meta row."""
    val = (
        spec_id,
        season,
        simc_version,
        baseline_dps,
        iterations,
        target_error,
        tier_config,
        updated_at,
        inputs_at,
        run_signature,
        revalidate_set,
        hero_talent_id,
        talent_code,
    )
    execute_with_retry(connection, cursor, INSERT_SIMC_BIS_META_SQL, val)
    return cursor.lastrowid


def touch_simc_bis_meta(connection, cursor, spec_id, season, updated_at):
    """Bump only a spec's queue position (`updated_at`) after a failed attempt.
    The last good items and their `inputs_at` stay, so the page freshness gate,
    not a failure, decides when they stop showing."""
    execute_with_retry(connection, cursor, TOUCH_SIMC_BIS_META_SQL, (spec_id, season, updated_at))


def fetch_simc_bis_completed(connection, cursor, spec_id, season):
    """Return {run_signature, revalidate_set, inputs_at, talent_code} of the
    spec's last completed run, or None when it has none."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_BIS_COMPLETED_SQL, (spec_id, season)
    )
    if not rows:
        return None
    row = rows[0]
    if isinstance(row, dict):
        return dict(row)
    return {"run_signature": row[0], "revalidate_set": row[1], "inputs_at": row[2],
            "talent_code": row[3]}


def insert_simc_bis_items_batch(connection, cursor, rows):
    """Bulk insert simc BiS per-slot ranked item rows.

    Each row must match INSERT_SIMC_BIS_ITEMS_SQL:
    (spec_id, season, slot, rank, item_id, bonus_list, ilevel, dps, dps_pct_gain,
     is_set_piece, item_set_id, enchant_id, gem_ids)
    """
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_SIMC_BIS_ITEMS_SQL, rows)
    return cursor.lastrowid


def insert_simc_bis_choices_batch(connection, cursor, rows):
    """Bulk insert simc non-gear choice rows (talents, comps, enchants, ...).

    Each row must match INSERT_SIMC_BIS_CHOICES_SQL:
    (spec_id, season, category, hero_talent_id, rank, choice, dps, dps_pct_gain)
    """
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_SIMC_BIS_CHOICES_SQL, rows)
    return cursor.rowcount


def fetch_simc_bis_choices(connection, cursor, spec_id, season, fresh_since):
    """Return the spec's simc choice rankings as {category: [{hero_talent_id,
    rank, choice, dps, dps_pct_gain, inputs_at, sim_hero_talent_id}, ...]}
    ordered by tree then rank. `sim_hero_talent_id` is the hero tree the gear and
    refinement phases ran on. A run older than `fresh_since` returns nothing."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_BIS_CHOICES_SQL, (spec_id, season, fresh_since)
    )
    out = {}
    for row in rows:
        if isinstance(row, dict):
            row = (row.get("category"), row.get("hero_talent_id"), row.get("rank"),
                   row.get("choice"), row.get("dps"), row.get("dps_pct_gain"),
                   row.get("inputs_at"), row.get("sim_hero_talent_id"))
        out.setdefault(row[0], []).append({
            "hero_talent_id": int(row[1]),
            "rank": int(row[2]),
            "choice": row[3],
            "dps": float(row[4]) if row[4] is not None else None,
            "dps_pct_gain": float(row[5]) if row[5] is not None else None,
            "inputs_at": row[6],
            "sim_hero_talent_id": int(row[7]) if row[7] is not None else None,
        })
    return out


def fetch_simc_bis_talent_code(connection, cursor, spec_id, season):
    """The talent export string the spec's last completed sim chose, or None."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_BIS_TALENT_CODE_SQL, (spec_id, season)
    )
    if not rows:
        return None
    row = rows[0]
    return row.get("talent_code") if isinstance(row, dict) else row[0]


def fetch_simc_bis_updated_at(connection, cursor, spec_id, season):
    """Return the `updated_at` datetime for a spec/season simc BiS run, or None."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_BIS_UPDATED_AT_SQL, (spec_id, season)
    )
    if not rows:
        return None
    row = rows[0]
    return row.get("updated_at") if isinstance(row, dict) else row[0]


def fetch_simc_bis(connection, cursor, spec_id, season, fresh_since=None):
    """Return simc BiS results as {slot: [ {item_id, bonus_list, ilevel, dps,
    dps_pct_gain, rank, is_set_piece, item_set_id, inputs_at}, ... ]} ordered by
    rank (1 = BiS). With `fresh_since` (see commonUtils.simc_fresh_cutoff) a run
    whose gear snapshot is older returns nothing."""
    if fresh_since is None:
        rows = fetch_with_retry(connection, cursor, FETCH_SIMC_BIS_ITEMS_SQL, (spec_id, season))
    else:
        rows = fetch_with_retry(
            connection, cursor, FETCH_SIMC_BIS_ITEMS_FRESH_SQL, (spec_id, season, fresh_since)
        )
    out = {}
    for row in rows:
        if isinstance(row, dict):
            slot = row.get("slot")
            entry = {
                "rank": int(row.get("rank")),
                "item_id": int(row.get("item_id")),
                "bonus_list": row.get("bonus_list"),
                "ilevel": int(row.get("ilevel")) if row.get("ilevel") is not None else None,
                "dps": float(row.get("dps")) if row.get("dps") is not None else None,
                "dps_pct_gain": float(row.get("dps_pct_gain")) if row.get("dps_pct_gain") is not None else None,
                "is_set_piece": bool(row.get("is_set_piece")),
                "item_set_id": int(row.get("item_set_id")) if row.get("item_set_id") is not None else None,
                "enchant_id": int(row.get("enchant_id")) if row.get("enchant_id") is not None else None,
                "gem_ids": row.get("gem_ids"),
                "inputs_at": row.get("inputs_at"),
            }
        else:
            slot = row[0]
            entry = {
                "rank": int(row[1]),
                "item_id": int(row[2]),
                "bonus_list": row[3],
                "ilevel": int(row[4]) if row[4] is not None else None,
                "dps": float(row[5]) if row[5] is not None else None,
                "dps_pct_gain": float(row[6]) if row[6] is not None else None,
                "is_set_piece": bool(row[7]),
                "item_set_id": int(row[8]) if row[8] is not None else None,
                "enchant_id": int(row[9]) if row[9] is not None else None,
                "gem_ids": row[10],
                "inputs_at": row[11],
            }
        out.setdefault(slot, []).append(entry)
    return out


# --------------------------------------------------------------------------
# simc BiS checkpoint / resume (simc_bis_progress[_meta])
#
# A heavy spec's full profileset run outlives one collector lifetime (the
# container restarts ~daily), so simcBis computes it in chunks and resumes from
# these tables. See the table comments in database.sql.
# --------------------------------------------------------------------------

FETCH_SIMC_PROGRESS_META_SQL = """
SELECT `run_signature`, `total_profilesets`, `baseline_dps`, `simc_version`,
       `started_at`, `last_attempt_at`, `failed`, `prep_snapshot`
FROM `Mythistone`.`simc_bis_progress_meta`
WHERE `spec_id` = %s AND `season` = %s
"""

FETCH_SIMC_PROGRESS_ACTIVITY_SQL = """
SELECT `spec_id`, `started_at`, `last_attempt_at`, `failed`
FROM `Mythistone`.`simc_bis_progress_meta`
WHERE `season` = %s
"""

FETCH_SIMC_PROGRESS_MEANS_SQL = """
SELECT `profileset_name`, `mean_dps`
FROM `Mythistone`.`simc_bis_progress`
WHERE `spec_id` = %s AND `season` = %s
"""

UPSERT_SIMC_PROGRESS_META_SQL = """
INSERT INTO `Mythistone`.`simc_bis_progress_meta`
(`spec_id`, `season`, `run_signature`, `total_profilesets`, `baseline_dps`,
 `simc_version`, `started_at`, `last_attempt_at`, `failed`, `prep_snapshot`)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  `run_signature` = VALUES(`run_signature`),
  `total_profilesets` = VALUES(`total_profilesets`),
  `baseline_dps` = COALESCE(VALUES(`baseline_dps`), `baseline_dps`),
  `simc_version` = COALESCE(VALUES(`simc_version`), `simc_version`),
  `last_attempt_at` = VALUES(`last_attempt_at`),
  `failed` = VALUES(`failed`),
  `prep_snapshot` = COALESCE(VALUES(`prep_snapshot`), `prep_snapshot`)
"""

INSERT_SIMC_PROGRESS_ROW_SQL = """
INSERT INTO `Mythistone`.`simc_bis_progress`
(`spec_id`, `season`, `profileset_name`, `mean_dps`, `updated_at`)
VALUES (%s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  `mean_dps` = VALUES(`mean_dps`),
  `updated_at` = VALUES(`updated_at`)
"""

DELETE_SIMC_PROGRESS_META_SQL = """
DELETE FROM `Mythistone`.`simc_bis_progress_meta`
WHERE `spec_id` = %s AND `season` = %s
"""


def fetch_simc_progress_meta(connection, cursor, spec_id, season):
    """Return the in-progress run header for a spec/season, or None if idle.

    Keys: run_signature, total_profilesets, baseline_dps, simc_version,
    started_at, last_attempt_at, failed, prep_snapshot."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_PROGRESS_META_SQL, (spec_id, season)
    )
    if not rows:
        return None
    row = rows[0]
    if isinstance(row, dict):
        return dict(row)
    return {
        "run_signature": row[0],
        "total_profilesets": row[1],
        "baseline_dps": row[2],
        "simc_version": row[3],
        "started_at": row[4],
        "last_attempt_at": row[5],
        "failed": row[6],
        "prep_snapshot": row[7],
    }


def fetch_simc_progress_activity(connection, cursor, season):
    """Return {spec_id: {started_at, last_attempt_at, failed}} for every
    in-progress run this season.

    Drives the collector's spec selection: an unfailed in-progress run keeps its
    (old) started_at as its queue position so it is resumed promptly after a
    restart; a failed one is ordered by last_attempt_at so it rotates to the
    back of the queue instead of monopolising the loop."""
    rows = fetch_with_retry(connection, cursor, FETCH_SIMC_PROGRESS_ACTIVITY_SQL, (season,))
    out = {}
    for row in rows:
        if isinstance(row, dict):
            out[int(row.get("spec_id"))] = {
                "started_at": row.get("started_at"),
                "last_attempt_at": row.get("last_attempt_at"),
                "failed": bool(row.get("failed")),
            }
        else:
            out[int(row[0])] = {
                "started_at": row[1],
                "last_attempt_at": row[2],
                "failed": bool(row[3]),
            }
    return out


def fetch_simc_progress_means(connection, cursor, spec_id, season):
    """Return {profileset_name: mean_dps} for all chunks already computed."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_SIMC_PROGRESS_MEANS_SQL, (spec_id, season)
    )
    out = {}
    for row in rows:
        if isinstance(row, dict):
            out[row.get("profileset_name")] = float(row.get("mean_dps"))
        else:
            out[row[0]] = float(row[1])
    return out


def upsert_simc_progress_meta(connection, cursor, spec_id, season, run_signature,
                              total_profilesets, baseline_dps, simc_version,
                              started_at, last_attempt_at, failed=False,
                              prep_snapshot=None):
    """Insert/refresh the in-progress run header. baseline_dps / simc_version /
    prep_snapshot are only overwritten when a non-NULL value is supplied
    (COALESCE), and started_at is never updated on duplicate (it anchors the
    run's queue position), so a failed chunk attempt can flip
    last_attempt_at/failed without clobbering the rest."""
    val = (spec_id, season, run_signature, total_profilesets, baseline_dps,
           simc_version, started_at, last_attempt_at, 1 if failed else 0,
           prep_snapshot)
    execute_with_retry(connection, cursor, UPSERT_SIMC_PROGRESS_META_SQL, val)


def insert_simc_progress_rows(connection, cursor, rows):
    """Upsert computed profileset rows. Each row:
    (spec_id, season, profileset_name, mean_dps, updated_at)."""
    if not rows:
        return 0
    executemany_with_retry(connection, cursor, INSERT_SIMC_PROGRESS_ROW_SQL, rows)
    return cursor.rowcount


def delete_simc_progress(connection, cursor, spec_id, season):
    """Drop all checkpoint state for a spec/season (progress rows cascade from
    the meta delete)."""
    execute_with_retry(connection, cursor, DELETE_SIMC_PROGRESS_META_SQL, (spec_id, season))


FETCH_TOP50_ENCHANT_RANKING_SQL = """
SELECT `slot_group`, `enchantment_id`, COUNT(*) AS cnt
FROM `Mythistone`.`top_player_loadout_enchants`
WHERE `spec_id` = %s AND `season` = %s
GROUP BY `slot_group`, `enchantment_id`
ORDER BY `slot_group`, cnt DESC, `enchantment_id`
"""


def fetch_top50_enchant_ranking(connection, cursor, spec_id, season):
    """Enchant popularity among the top-50 player loadouts.

    Returns {slot_group: [(enchantment_id, count), ...]} most-popular-first.
    """
    rows = fetch_with_retry(
        connection, cursor, FETCH_TOP50_ENCHANT_RANKING_SQL, (spec_id, season)
    )
    out = {}
    for row in rows:
        if isinstance(row, dict):
            sg, eid, cnt = row.get("slot_group"), row.get("enchantment_id"), row.get("cnt")
        else:
            sg, eid, cnt = row[0], row[1], row[2]
        out.setdefault(sg, []).append((int(eid), int(cnt)))
    return out


FETCH_TOP50_GEM_RANKING_SQL = """
SELECT `gem_item_id`, SUM(`usage_count`) AS cnt
FROM `Mythistone`.`top_player_loadout_gems`
WHERE `spec_id` = %s AND `season` = %s
GROUP BY `gem_item_id`
ORDER BY cnt DESC, `gem_item_id`
"""


def fetch_top50_gem_ranking(connection, cursor, spec_id, season):
    """Gem popularity among the top-50 player loadouts (spec-wide, not per item).

    Returns [(gem_item_id, count), ...] most-popular-first.
    """
    rows = fetch_with_retry(
        connection, cursor, FETCH_TOP50_GEM_RANKING_SQL, (spec_id, season)
    )
    out = []
    for row in rows:
        if isinstance(row, dict):
            gid, cnt = row.get("gem_item_id"), row.get("cnt")
        else:
            gid, cnt = row[0], row[1]
        out.append((int(gid), int(cnt)))
    return out


FETCH_TOP_GEMS_SPEC_WIDE_SQL = """
SELECT `socket_item_id`, SUM(`run_count`) AS cnt
FROM `Mythistone`.`global_aggregated_item_sockets`
WHERE `spec_id` = %s AND `season` = %s
GROUP BY `socket_item_id`
ORDER BY cnt DESC, `socket_item_id`
"""


def fetch_top_gems_spec_wide(connection, cursor, spec_id, season):
    """Spec-wide gem popularity from the global socket aggregation (fallback for
    fetch_top50_gem_ranking when a spec has no top-50 loadout data yet).

    Returns [(gem_item_id, count), ...] most-popular-first. socket_item_id is
    stored as a varchar; non-numeric values are skipped.
    """
    rows = fetch_with_retry(
        connection, cursor, FETCH_TOP_GEMS_SPEC_WIDE_SQL, (spec_id, season)
    )
    out = []
    for row in rows:
        if isinstance(row, dict):
            gid, cnt = row.get("socket_item_id"), row.get("cnt")
        else:
            gid, cnt = row[0], row[1]
        try:
            out.append((int(gid), int(cnt)))
        except (TypeError, ValueError):
            continue
    return out


FETCH_SIMC_BIS_OVERVIEW_SQL = """
SELECT `spec_id`, `baseline_dps`, `simc_version`, `tier_config`, `iterations`, `target_error`, `updated_at`
FROM `Mythistone`.`simc_bis_meta`
WHERE `season` = %s AND `baseline_dps` IS NOT NULL
"""


def fetch_simc_bis_overview(connection, cursor, season):
    """All specs' converged BiS-set DPS for a season (tierlist page input).

    Failed runs write meta rows without baseline_dps; those are filtered out.
    Returns [{spec_id, baseline_dps, simc_version, tier_config, iterations,
    target_error, updated_at}, ...].
    """
    rows = fetch_with_retry(connection, cursor, FETCH_SIMC_BIS_OVERVIEW_SQL, (season,))
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(
                {
                    "spec_id": int(row.get("spec_id")),
                    "baseline_dps": float(row.get("baseline_dps")),
                    "simc_version": row.get("simc_version"),
                    "tier_config": row.get("tier_config"),
                    "iterations": int(row.get("iterations")) if row.get("iterations") is not None else None,
                    "target_error": float(row.get("target_error")) if row.get("target_error") is not None else None,
                    "updated_at": row.get("updated_at"),
                }
            )
        else:
            out.append(
                {
                    "spec_id": int(row[0]),
                    "baseline_dps": float(row[1]),
                    "simc_version": row[2],
                    "tier_config": row[3],
                    "iterations": int(row[4]) if row[4] is not None else None,
                    "target_error": float(row[5]) if row[5] is not None else None,
                    "updated_at": row[6],
                }
            )
    return out


# ---------------------------------------------------------------------------
# Season-rollover wipe handshake (see database.sql `wipe_control` / ev_season_wipe)
# ---------------------------------------------------------------------------
def read_wipe_control():
    """Return the single-row wipe_control state as a dict, or None if the table
    does not exist yet (older DBs without the rollover-wipe feature applied)."""
    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT request_season, done_season, collector_paused, "
                "collector_beat, requested_at FROM wipe_control WHERE id = 1"
            )
            row = cursor.fetchone()
        finally:
            cursor.close()
        conn.commit()  # release the read's MDL under the pool's autocommit=0 default
        if not row:
            return None
        return {
            "request_season": int(row["request_season"]),
            "done_season": int(row["done_season"]),
            "collector_paused": int(row["collector_paused"]),
            "collector_beat": int(row["collector_beat"]),
            "requested_at": int(row["requested_at"]),
        }
    except mysql.connector.errors.ProgrammingError as err:
        # ER_NO_SUCH_TABLE (1146): feature not deployed to this DB — treat as "no wipe".
        if err.errno == 1146:
            return None
        raise
    finally:
        conn.close()


def set_collector_wipe_state(paused, beat_ms):
    """Collector ack: record whether its writers are currently quiesced plus a
    heartbeat (unix ms). Best-effort; no-op if the table is absent."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE wipe_control SET collector_paused = %s, collector_beat = %s "
                "WHERE id = 1",
                (1 if paused else 0, int(beat_ms)),
            )
        finally:
            cursor.close()
        conn.commit()
    except mysql.connector.errors.ProgrammingError as err:
        if err.errno == 1146:
            return
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Nightly aggregation health (see database.sql `agg_pipeline_log`). sp_run_agg_step
# logs a failed step and carries on, so nothing else reports a broken aggregate.
# ---------------------------------------------------------------------------

# 'equipment' is the first step sp_run_agg_pipeline calls, so its newest row
# marks where the latest run begins. season_wipe:* rows share the log but are
# not pipeline steps.
FETCH_LATEST_AGG_RUN_SQL = """
SELECT step, started_at, finished_at, error,
       TIMESTAMPDIFF(SECOND, started_at, NOW()) AS age_seconds,
       IS_USED_LOCK('agg_pipeline') IS NOT NULL AS lock_held
FROM agg_pipeline_log
WHERE started_at >= (
        SELECT MAX(started_at) FROM agg_pipeline_log WHERE step = 'equipment'
      )
  AND LEFT(step, 12) <> 'season_wipe:'
ORDER BY id
"""


def fetch_latest_agg_run(connection, cursor):
    """Every step of the most recent nightly pipeline run, oldest first, as
    dicts: step, started_at, finished_at, error, age_seconds (since the step
    started, by the DB clock) and lock_held. Empty when the pipeline has never run.

    lock_held is whether a session holds the agg_pipeline named lock right now,
    which the nightly event does for its whole run. A step with no finished_at
    while the lock is free did not finish: its session was killed or the server
    restarted, and sp_run_agg_step never got to write the error."""
    rows = fetch_with_retry(connection, cursor, FETCH_LATEST_AGG_RUN_SQL)
    return [
        {
            "step": row[0],
            "started_at": row[1],
            "finished_at": row[2],
            "error": row[3],
            "age_seconds": int(row[4]) if row[4] is not None else None,
            "lock_held": bool(row[5]),
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Trend bar snapshots (see database.sql `trend_snapshot`) — a weekly per-entity
# freeze used to show week-over-week movement in the "Top Trends" bar. The
# snapshot writer (snapshotTrends.py) reads the current aggregates and upserts
# one row per (week_id, feed, group_key, entity_key); the page generators read
# the previous week back via fetch_trend_week + pageGeneration.build_trends.
# ---------------------------------------------------------------------------

FETCH_CURRENT_PERIOD_SQL = """
SELECT MAX(period_id) AS cur_period
FROM season_periods
WHERE season = %s
  AND start_timestamp <= CAST(UNIX_TIMESTAMP() * 1000 AS UNSIGNED)
"""


def fetch_current_period(connection, cursor, season):
    """The current reset week: the highest period whose window has started for
    this season (season_periods timestamps are unix milliseconds — same idiom as
    fetch_dungeon_timed_runs_last_two_periods). Returns an int week_id or None
    when no period has started yet."""
    rows = fetch_with_retry(connection, cursor, FETCH_CURRENT_PERIOD_SQL, (season,))
    if not rows or rows[0][0] is None:
        return None
    return int(rows[0][0])


FETCH_RECENT_TREND_WEEKS_SQL = """
SELECT DISTINCT week_id
FROM Mythistone.trend_snapshot
ORDER BY week_id DESC
LIMIT %s
"""


def fetch_recent_trend_weeks(connection, cursor, limit=2):
    """The most recent distinct week_ids that have snapshots (newest first).
    build_trends compares the latest two."""
    rows = fetch_with_retry(connection, cursor, FETCH_RECENT_TREND_WEEKS_SQL, (int(limit),))
    return [int(r[0]) for r in rows]


FETCH_TREND_WEEK_EXISTS_SQL = """
SELECT 1 FROM Mythistone.trend_snapshot WHERE week_id = %s LIMIT 1
"""


def fetch_trend_week_exists(connection, cursor, week_id):
    """True if this reset week already has a snapshot. The writer is write-once
    per period: it freezes each week at its first build so week-over-week deltas
    span a full reset period rather than collapsing to a day right after a reset."""
    rows = fetch_with_retry(connection, cursor, FETCH_TREND_WEEK_EXISTS_SQL, (int(week_id),))
    return bool(rows)


FETCH_TREND_FEED_WEEK_EXISTS_SQL = """
SELECT 1 FROM Mythistone.trend_snapshot WHERE feed = %s AND week_id = %s LIMIT 1
"""


def fetch_trend_feed_week_exists(connection, cursor, feed, week_id):
    """True if this reset week already has a snapshot for one specific feed. Lets a
    producer that owns a single feed the main snapshot step doesn't write (the sim
    tierlist) stay write-once per period without re-freezing the whole week."""
    rows = fetch_with_retry(
        connection, cursor, FETCH_TREND_FEED_WEEK_EXISTS_SQL, (feed, int(week_id))
    )
    return bool(rows)


FETCH_PREV_TREND_WEEK_SQL = """
SELECT MAX(week_id) FROM Mythistone.trend_snapshot WHERE week_id < %s
"""


def fetch_prev_trend_week(connection, cursor, current_week_id):
    """The most recent stored baseline strictly older than the current reset week
    — i.e. "last week's snapshotted value" that build_trends diffs the live current
    against. None when no prior week exists yet."""
    rows = fetch_with_retry(connection, cursor, FETCH_PREV_TREND_WEEK_SQL, (int(current_week_id),))
    if not rows or rows[0][0] is None:
        return None
    return int(rows[0][0])


FETCH_TREND_WEEK_SQL = """
SELECT feed, group_key, entity_key, label, tier, rank_pos, score, popularity, run_count
FROM Mythistone.trend_snapshot
WHERE week_id = %s
"""


def fetch_trend_week(connection, cursor, week_id):
    """Every snapshot row of one week as {(feed, group_key): {entity_key: row}}.
    One round trip for a whole build instead of one per feed and page
    (pageGeneration.build_trends)."""
    rows = fetch_with_retry(connection, cursor, FETCH_TREND_WEEK_SQL, (int(week_id),))
    week = {}
    for r in rows:
        week.setdefault((r[0], r[1]), {})[r[2]] = {
            "week_id": int(week_id),
            "entity_key": r[2],
            "label": r[3],
            "tier": None if r[4] is None else int(r[4]),
            "rank_pos": None if r[5] is None else int(r[5]),
            "score": None if r[6] is None else float(r[6]),
            "popularity": float(r[7]),
            "run_count": int(r[8]),
        }
    return week


UPSERT_TREND_ROW_SQL = """
INSERT INTO Mythistone.trend_snapshot
  (week_id, feed, group_key, entity_key, label, tier, rank_pos, score, popularity, run_count)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  label = VALUES(label),
  tier = VALUES(tier),
  rank_pos = VALUES(rank_pos),
  score = VALUES(score),
  popularity = VALUES(popularity),
  run_count = VALUES(run_count)
"""


def upsert_trend_rows(connection, cursor, rows):
    """Idempotent bulk write of snapshot rows. Each row is a 10-tuple matching
    UPSERT_TREND_ROW_SQL's column order. The ON DUPLICATE clause makes --force
    re-snapshots and --debug reruns safe; the normal writer is write-once per
    period (snapshotTrends guards on fetch_trend_week_exists)."""
    if not rows:
        return
    executemany_with_retry(connection, cursor, UPSERT_TREND_ROW_SQL, rows)


DELETE_OLD_TREND_WEEKS_SQL = """
DELETE FROM Mythistone.trend_snapshot WHERE week_id < %s
"""


def prune_trend_snapshots(connection, cursor, keep_from_week):
    """Drop snapshots older than keep_from_week (retention bound). Cheap; the
    table is only a few thousand rows per week."""
    execute_with_retry(connection, cursor, DELETE_OLD_TREND_WEEKS_SQL, (int(keep_from_week),))


# --- snapshot source fetchers (per-spec / per-dungeon, small result sets) -----

FETCH_TALENT_USAGE_SQL = """
SELECT talent_id, tree, SUM(run_count) AS run_count
FROM (
  SELECT talent_id, 'spec'  AS tree, run_count FROM Mythistone.aggregated_spec_talent  WHERE spec_id = %s AND season = %s
  UNION ALL
  SELECT talent_id, 'class' AS tree, run_count FROM Mythistone.aggregated_class_talent WHERE spec_id = %s AND season = %s
  UNION ALL
  SELECT talent_id, 'hero'  AS tree, run_count FROM Mythistone.aggregated_hero_talent  WHERE spec_id = %s AND season = %s
) u
GROUP BY talent_id, tree
ORDER BY run_count DESC
"""


def fetch_talent_usage(connection, cursor, spec_id, season):
    """Per-talent pickrate for a spec, rolled up across dungeon/hero-tree splits
    for all three talent tables. Returns [{talent_id, tree, run_count}]."""
    params = (spec_id, season, spec_id, season, spec_id, season)
    rows = fetch_with_retry(connection, cursor, FETCH_TALENT_USAGE_SQL, params)
    return [
        {"talent_id": int(r[0]), "tree": r[1], "run_count": int(r[2])} for r in rows
    ]


FETCH_EQUIPMENT_USAGE_SQL = """
SELECT slot, item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_equipment
WHERE spec_id = %s AND season = %s
GROUP BY slot, item_id
"""


def fetch_equipment_usage(connection, cursor, spec_id, season):
    """All per-slot item usage for a spec (small — a few hundred rows). The
    writer keeps top-N per slot and computes each slot's share denominator."""
    params = (spec_id, season)
    rows = fetch_with_retry(connection, cursor, FETCH_EQUIPMENT_USAGE_SQL, params)
    return [
        {"slot": r[0], "item_id": str(r[1]), "run_count": int(r[2])} for r in rows
    ]


FETCH_EMBELLISHMENT_USAGE_SQL = """
SELECT item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_embellishments
WHERE spec_id = %s AND season = %s
GROUP BY item_id
ORDER BY run_count DESC
"""

FETCH_CRAFTED_USAGE_SQL = """
SELECT item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_crafted_items
WHERE spec_id = %s AND season = %s
GROUP BY item_id
ORDER BY run_count DESC
"""

FETCH_GEM_USAGE_SQL = """
SELECT socket_item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_item_sockets
WHERE spec_id = %s AND season = %s
GROUP BY socket_item_id
ORDER BY run_count DESC
"""


def _fetch_id_run_pairs(connection, cursor, sql, spec_id, season):
    rows = fetch_with_retry(connection, cursor, sql, (spec_id, season))
    return [{"item_id": str(r[0]), "run_count": int(r[1])} for r in rows]


def fetch_embellishment_usage(connection, cursor, spec_id, season):
    return _fetch_id_run_pairs(connection, cursor, FETCH_EMBELLISHMENT_USAGE_SQL, spec_id, season)


def fetch_crafted_usage(connection, cursor, spec_id, season):
    return _fetch_id_run_pairs(connection, cursor, FETCH_CRAFTED_USAGE_SQL, spec_id, season)


def fetch_gem_usage(connection, cursor, spec_id, season):
    """Gem popularity for a spec: socket_item_id usage summed across the items it
    was socketed into. Returns [{item_id (=gem), run_count}]."""
    return _fetch_id_run_pairs(connection, cursor, FETCH_GEM_USAGE_SQL, spec_id, season)


FETCH_MISSIVE_USAGE_SQL = """
SELECT item_id, SUM(run_count) AS run_count
FROM Mythistone.global_aggregated_missives
WHERE spec_id = %s AND season = %s
GROUP BY item_id
ORDER BY run_count DESC
"""


def fetch_missive_usage(connection, cursor, spec_id, season):
    """Missive popularity for a spec, shaped like the other snapshot misc feeds:
    [{item_id, run_count}]. (fetch_missive_count returns positional tuples with
    the crafting max-key columns, the wrong shape for the trend snapshot.)"""
    return _fetch_id_run_pairs(connection, cursor, FETCH_MISSIVE_USAGE_SQL, spec_id, season)




def insert_bot_command_usage(connection, cursor, season, command, outcome):
    """Record one Discord bot slash-command invocation. The bot's session is
    autocommit=1 (configure_read_session), so the row commits immediately."""
    execute_with_retry(
        connection,
        cursor,
        "INSERT INTO Mythistone.bot_command_usage (season, command, outcome) VALUES (%s, %s, %s)",
        (season, command, outcome),
    )


def fetch_bot_command_usage_24h(connection, cursor):
    """Bot command usage over the last 24 hours: [(command, outcome, count)]."""
    return fetch_with_retry(
        connection,
        cursor,
        """
        SELECT command, outcome, COUNT(*)
        FROM Mythistone.bot_command_usage
        WHERE used_at >= NOW() - INTERVAL 24 HOUR
        GROUP BY command, outcome
        """,
    )


def upsert_bot_news_channel(connection, cursor, guild_id, channel_id, set_by):
    """Point a server's daily-post subscription at ``channel_id`` (one per guild)."""
    execute_with_retry(
        connection,
        cursor,
        """
        INSERT INTO Mythistone.bot_news_channels (guild_id, channel_id, set_by)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE channel_id = VALUES(channel_id), set_by = VALUES(set_by)
        """,
        (guild_id, channel_id, set_by),
    )


def delete_bot_news_channel(connection, cursor, guild_id):
    """Remove a server's subscription. Returns the number of rows deleted (0 or 1).
    Non-autocommit callers (CI) must commit."""
    execute_with_retry(
        connection,
        cursor,
        "DELETE FROM Mythistone.bot_news_channels WHERE guild_id = %s",
        (guild_id,),
    )
    return cursor.rowcount


def fetch_bot_news_channel(connection, cursor, guild_id):
    """The subscribed channel id for one server, or None."""
    rows = fetch_with_retry(
        connection,
        cursor,
        "SELECT channel_id FROM Mythistone.bot_news_channels WHERE guild_id = %s",
        (guild_id,),
    )
    return int(rows[0][0]) if rows else None


def fetch_bot_news_channels(connection, cursor):
    """Every subscription: [(guild_id, channel_id)]."""
    return fetch_with_retry(
        connection,
        cursor,
        "SELECT guild_id, channel_id FROM Mythistone.bot_news_channels ORDER BY guild_id",
    )


# ---------------------------------------------------------------------------
# Warcraft Logs pull intelligence (wcl_* tables)
# ---------------------------------------------------------------------------
# The per-run writes (aggregate deltas, example logs, processed mark, queue delete) take
# only a cursor and never commit: call them inside run_in_transaction, which re-runs the
# whole unit on a deadlock or lock wait. The *_with_retry helpers would retry one statement
# after rolling back the rest of the run.

UPSERT_WCL_PULL_FAMILIES_SQL = """
INSERT IGNORE INTO Mythistone.wcl_pull_families (family_id, family_key)
VALUES (%s, %s)
"""

UPSERT_WCL_PULL_DAILY_SQL = """
INSERT INTO Mythistone.wcl_pull_daily
  (bucket_date, dungeon_id, pull_key, encounter_id, pulls, duration_ms_sum, pulls_with_death)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  encounter_id = VALUES(encounter_id),
  pulls = pulls + VALUES(pulls),
  duration_ms_sum = duration_ms_sum + VALUES(duration_ms_sum),
  pulls_with_death = pulls_with_death + VALUES(pulls_with_death)
"""

UPSERT_WCL_SPEC_PULL_DAILY_SQL = """
INSERT INTO Mythistone.wcl_spec_pull_daily (bucket_date, dungeon_id, spec_id, family_id, player_pulls)
VALUES (%s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE player_pulls = player_pulls + VALUES(player_pulls)
"""

UPSERT_WCL_NPC_DAILY_SQL = """
INSERT INTO Mythistone.wcl_npc_daily (bucket_date, dungeon_id, npc_id, mobs_engaged, alive_ms_sum)
VALUES (%s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  mobs_engaged = mobs_engaged + VALUES(mobs_engaged),
  alive_ms_sum = alive_ms_sum + VALUES(alive_ms_sum)
"""

UPSERT_WCL_ENEMY_SPELL_DAILY_SQL = """
INSERT INTO Mythistone.wcl_enemy_spell_daily
  (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, casts, mobs_casting)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  casts = casts + VALUES(casts),
  mobs_casting = mobs_casting + VALUES(mobs_casting)
"""

UPSERT_WCL_ENEMY_SPELL_TIMING_DAILY_SQL = """
INSERT INTO Mythistone.wcl_enemy_spell_timing_daily
  (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, kind, bin, n)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE n = n + VALUES(n)
"""

UPSERT_WCL_PLAYER_CD_DAILY_SQL = """
INSERT INTO Mythistone.wcl_player_cd_daily
  (bucket_date, dungeon_id, spec_id, family_id, spell_id, casts, players_casting)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  casts = casts + VALUES(casts),
  players_casting = players_casting + VALUES(players_casting)
"""

UPSERT_WCL_PLAYER_CD_RELATION_DAILY_SQL = """
INSERT INTO Mythistone.wcl_player_cd_relation_daily
  (bucket_date, dungeon_id, spec_id, family_id, spell_id, enemy_spell_id, enemy_npc_id, n, offset_s_sum,
   abs_offset_s_sum)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  n = n + VALUES(n),
  offset_s_sum = offset_s_sum + VALUES(offset_s_sum),
  abs_offset_s_sum = abs_offset_s_sum + VALUES(abs_offset_s_sum)
"""

UPSERT_WCL_PLAYER_CD_USAGE_DAILY_SQL = """
INSERT INTO Mythistone.wcl_player_cd_usage_daily
  (bucket_date, dungeon_id, spec_id, family_id, spell_id, players_casting, casts_sum, possible_sum, first_use_s_sum)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  players_casting = players_casting + VALUES(players_casting),
  casts_sum = casts_sum + VALUES(casts_sum),
  possible_sum = possible_sum + VALUES(possible_sum),
  first_use_s_sum = first_use_s_sum + VALUES(first_use_s_sum)
"""

UPSERT_WCL_PLAYER_CD_TARGET_DAILY_SQL = """
INSERT INTO Mythistone.wcl_player_cd_target_daily
  (bucket_date, dungeon_id, spec_id, family_id, spell_id, target_npc_id, n)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE n = n + VALUES(n)
"""

UPSERT_WCL_ENEMY_SPELL_INTERRUPT_DAILY_SQL = """
INSERT INTO Mythistone.wcl_enemy_spell_interrupt_daily
  (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, interrupts)
VALUES (%s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE interrupts = interrupts + VALUES(interrupts)
"""

UPSERT_WCL_LUST_DAILY_SQL = """
INSERT INTO Mythistone.wcl_lust_daily
  (bucket_date, dungeon_id, pull_key, time_bin, hp_bin, prev_spell_id, prev_npc_id, n)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE n = n + VALUES(n)
"""

UPSERT_WCL_PLAYER_DEATH_DAILY_SQL = """
INSERT INTO Mythistone.wcl_player_death_daily
  (bucket_date, dungeon_id, pull_key, killing_spell_id, killer_npc_id, deaths)
VALUES (%s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE deaths = deaths + VALUES(deaths)
"""

UPSERT_WCL_EXAMPLE_LOG_SQL = """
INSERT INTO Mythistone.wcl_example_logs
  (dungeon_id, pull_key, spec_id, spell_id, report_code, fight_id,
   pull_start_ms, pull_end_ms, keystone_level, run_start_ms, wcl_pull_id, isolated)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  pull_start_ms = VALUES(pull_start_ms),
  pull_end_ms = VALUES(pull_end_ms),
  keystone_level = VALUES(keystone_level),
  run_start_ms = VALUES(run_start_ms),
  wcl_pull_id = VALUES(wcl_pull_id),
  isolated = VALUES(isolated)
"""

# The window function keeps the derived table materialized, so it may read the table the
# DELETE writes (no error 1093).
TRIM_WCL_EXAMPLE_LOGS_SQL = """
DELETE e FROM Mythistone.wcl_example_logs e
JOIN (
  SELECT report_code, fight_id,
         ROW_NUMBER() OVER (ORDER BY isolated DESC, keystone_level DESC, run_start_ms DESC,
                                     report_code, fight_id) AS rn
  FROM Mythistone.wcl_example_logs
  WHERE dungeon_id = %s AND pull_key = %s AND spec_id = %s AND spell_id = %s
) ranked ON ranked.report_code = e.report_code AND ranked.fight_id = e.fight_id
WHERE e.dungeon_id = %s AND e.pull_key = %s AND e.spec_id = %s AND e.spell_id = %s
  AND ranked.rn > 3
"""

INSERT_WCL_PROCESSED_RUN_SQL = """
INSERT INTO Mythistone.wcl_processed_runs
  (report_code, fight_id, run_fingerprint, dungeon_id, run_start_ms, status)
VALUES (%s, %s, %s, %s, %s, %s)
"""

FETCH_WCL_PROCESSED_RUNS_SQL = """
SELECT report_code, fight_id FROM Mythistone.wcl_processed_runs
WHERE (report_code, fight_id) IN ({placeholders})
"""

FETCH_WCL_QUEUED_RUNS_SQL = """
SELECT report_code, fight_id FROM Mythistone.wcl_fight_queue
WHERE (report_code, fight_id) IN ({placeholders})
"""

FETCH_WCL_PROCESSED_FINGERPRINTS_SQL = """
SELECT run_fingerprint FROM Mythistone.wcl_processed_runs
WHERE run_fingerprint IN ({placeholders})
"""

# A run found again keeps its attempts and last error, and the count of its least covered spec.
UPSERT_WCL_FIGHT_QUEUE_SQL = """
INSERT INTO Mythistone.wcl_fight_queue
  (report_code, fight_id, dungeon_id, run_start_ms, keystone_level, spec_runs)
VALUES (%s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE spec_runs = LEAST(spec_runs, VALUES(spec_runs))
"""

# A run has one winning pull per boss, so the most logged boss gives the spec's runs.
FETCH_WCL_SPEC_DUNGEON_RUNS_SQL = """
SELECT COALESCE(MAX(player_pulls), 0)
FROM Mythistone.aggregated_wcl_spec_pull
WHERE spec_id = %s AND dungeon_id = %s AND family_key LIKE 'b:%%'
"""

POP_WCL_FIGHT_QUEUE_SQL = """
SELECT report_code, fight_id, dungeon_id, run_start_ms, keystone_level, attempts
FROM Mythistone.wcl_fight_queue
WHERE attempts < 3
ORDER BY spec_runs, run_start_ms DESC
LIMIT %s
"""

COUNT_WCL_FIGHT_QUEUE_SQL = """
SELECT COUNT(*) FROM Mythistone.wcl_fight_queue WHERE attempts < 3
"""

RECORD_WCL_FIGHT_ATTEMPT_SQL = """
UPDATE Mythistone.wcl_fight_queue
SET attempts = attempts + 1, last_error = %s
WHERE report_code = %s AND fight_id = %s
"""

DELETE_WCL_FIGHT_QUEUE_SQL = """
DELETE FROM Mythistone.wcl_fight_queue WHERE report_code = %s AND fight_id = %s
"""

FETCH_WCL_CRAWL_STATE_SQL = """
SELECT dungeon_id, spec_id, last_swept_at, fresh_rows
FROM Mythistone.wcl_crawl_state
ORDER BY last_swept_at ASC, dungeon_id, spec_id
"""

UPSERT_WCL_CRAWL_STATE_SQL = """
INSERT INTO Mythistone.wcl_crawl_state (dungeon_id, spec_id, last_swept_at, fresh_rows)
VALUES (%s, %s, UTC_TIMESTAMP(), %s)
ON DUPLICATE KEY UPDATE last_swept_at = VALUES(last_swept_at), fresh_rows = VALUES(fresh_rows)
"""


def _executemany_in_txn(cursor, sql, rows):
    if rows:
        cursor.executemany(sql, rows)


def wcl_family_id(family_key):
    """The 8-byte wcl_pull_families id of a family_key, equal to UNHEX(LEFT(MD5(family_key), 16))."""
    return hashlib.md5(family_key.encode("ascii")).digest()[:8]


def upsert_wcl_pull_families(cursor, rows):
    """rows: (family_id, family_key). Sorted so concurrent writers take the rows in primary-key order."""
    _executemany_in_txn(cursor, UPSERT_WCL_PULL_FAMILIES_SQL, sorted(set(rows)))


def upsert_wcl_pull_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, pull_key, encounter_id, pulls, duration_ms_sum, pulls_with_death)."""
    _executemany_in_txn(cursor, UPSERT_WCL_PULL_DAILY_SQL, rows)


def upsert_wcl_spec_pull_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, spec_id, family_id, player_pulls)."""
    _executemany_in_txn(cursor, UPSERT_WCL_SPEC_PULL_DAILY_SQL, rows)


def upsert_wcl_npc_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, npc_id, mobs_engaged, alive_ms_sum)."""
    _executemany_in_txn(cursor, UPSERT_WCL_NPC_DAILY_SQL, rows)


def upsert_wcl_enemy_spell_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, casts, mobs_casting)."""
    _executemany_in_txn(cursor, UPSERT_WCL_ENEMY_SPELL_DAILY_SQL, rows)


def upsert_wcl_enemy_spell_timing_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, kind, bin, n), kind one of
    'first', 'recast', 'fight', 'death'."""
    _executemany_in_txn(cursor, UPSERT_WCL_ENEMY_SPELL_TIMING_DAILY_SQL, rows)


def upsert_wcl_player_cd_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, spec_id, family_id, spell_id, casts, players_casting)."""
    _executemany_in_txn(cursor, UPSERT_WCL_PLAYER_CD_DAILY_SQL, rows)


def upsert_wcl_player_cd_relation_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, spec_id, family_id, spell_id, enemy_spell_id, enemy_npc_id, n,
    offset_s_sum, abs_offset_s_sum). offset_s_sum: seconds from the enemy cast to the press, negative
    when the press came first."""
    _executemany_in_txn(cursor, UPSERT_WCL_PLAYER_CD_RELATION_DAILY_SQL, rows)


def upsert_wcl_player_cd_usage_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, spec_id, family_id, spell_id, players_casting, casts_sum,
    possible_sum, first_use_s_sum). first_use_s_sum: whole seconds, never negative."""
    _executemany_in_txn(cursor, UPSERT_WCL_PLAYER_CD_USAGE_DAILY_SQL, rows)


def upsert_wcl_player_cd_target_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, spec_id, family_id, spell_id, target_npc_id, n)."""
    _executemany_in_txn(cursor, UPSERT_WCL_PLAYER_CD_TARGET_DAILY_SQL, rows)


def upsert_wcl_enemy_spell_interrupt_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, encounter_id, npc_id, spell_id, interrupts)."""
    _executemany_in_txn(cursor, UPSERT_WCL_ENEMY_SPELL_INTERRUPT_DAILY_SQL, rows)


def upsert_wcl_lust_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, pull_key, time_bin, hp_bin, prev_spell_id, prev_npc_id, n)."""
    _executemany_in_txn(cursor, UPSERT_WCL_LUST_DAILY_SQL, rows)


def upsert_wcl_player_death_daily(cursor, rows):
    """rows: (bucket_date, dungeon_id, pull_key, killing_spell_id, killer_npc_id, deaths)."""
    _executemany_in_txn(cursor, UPSERT_WCL_PLAYER_DEATH_DAILY_SQL, rows)


def upsert_wcl_example_logs(cursor, rows):
    """rows: (dungeon_id, pull_key, spec_id, spell_id, report_code, fight_id, pull_start_ms,
    pull_end_ms, keystone_level, run_start_ms, wcl_pull_id, isolated). wcl_pull_id is None when no
    WCL pull matched, isolated is 1 when no other pull of the run overlapped this one. Then keeps the
    3 best rows (isolated first, then highest key) of every (dungeon_id, pull_key, spec_id, spell_id)
    the rows touched."""
    _executemany_in_txn(cursor, UPSERT_WCL_EXAMPLE_LOG_SQL, rows)
    groups = sorted({tuple(r[:4]) for r in rows})
    _executemany_in_txn(cursor, TRIM_WCL_EXAMPLE_LOGS_SQL, [g + g for g in groups])


def insert_wcl_processed_run(cursor, report_code, fight_id, run_fingerprint, dungeon_id,
                             run_start_ms, status):
    """status: 'done', 'skipped' or 'failed'. run_fingerprint: the 20-byte sha1 digest."""
    cursor.execute(INSERT_WCL_PROCESSED_RUN_SQL,
                   (report_code, fight_id, run_fingerprint, dungeon_id, run_start_ms, status))


def delete_wcl_fight_queue(cursor, report_code, fight_id):
    cursor.execute(DELETE_WCL_FIGHT_QUEUE_SQL, (report_code, fight_id))


def _fetch_wcl_run_keys(connection, cursor, sql, keys):
    keys = list(keys)
    if not keys:
        return set()
    sql = sql.format(placeholders=", ".join(["(%s, %s)"] * len(keys)))
    rows = fetch_with_retry(connection, cursor, sql, [v for k in keys for v in k])
    return {(code, int(fight)) for code, fight in rows}


def fetch_wcl_processed_runs(connection, cursor, keys):
    """The (report_code, fight_id) pairs of ``keys`` that are already processed, as a set."""
    return _fetch_wcl_run_keys(connection, cursor, FETCH_WCL_PROCESSED_RUNS_SQL, keys)


def fetch_wcl_queued_runs(connection, cursor, keys):
    """The (report_code, fight_id) pairs of ``keys`` that are already in the fight queue, as a set."""
    return _fetch_wcl_run_keys(connection, cursor, FETCH_WCL_QUEUED_RUNS_SQL, keys)


def fetch_wcl_processed_fingerprints(connection, cursor, fingerprints):
    """The 20-byte fingerprints of ``fingerprints`` that are already processed, as a set of bytes."""
    fingerprints = list(fingerprints)
    if not fingerprints:
        return set()
    sql = FETCH_WCL_PROCESSED_FINGERPRINTS_SQL.format(placeholders=", ".join(["%s"] * len(fingerprints)))
    return {bytes(r[0]) for r in fetch_with_retry(connection, cursor, sql, fingerprints)}


def upsert_wcl_fight_queue(connection, cursor, rows):
    """rows: (report_code, fight_id, dungeon_id, run_start_ms, keystone_level, spec_runs), spec_runs
    being fetch_wcl_spec_dungeon_runs of the spec whose ranking lists the run. Does not commit."""
    if rows:
        executemany_with_retry(connection, cursor, UPSERT_WCL_FIGHT_QUEUE_SQL, rows)


def fetch_wcl_spec_dungeon_runs(connection, cursor, spec_id, dungeon_id):
    """Roughly how many runs of the 14-day window cover the spec in the dungeon, as of last night."""
    return int(fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_DUNGEON_RUNS_SQL, (spec_id, str(dungeon_id)))[0][0])


def pop_wcl_fight_queue(connection, cursor, limit):
    """Up to ``limit`` queued fights with fewer than 3 attempts, least covered spec first, then newest:
    [(report_code, fight_id, dungeon_id, run_start_ms, keystone_level, attempts)]. They stay
    queued until delete_wcl_fight_queue runs in the run's transaction."""
    return fetch_with_retry(connection, cursor, POP_WCL_FIGHT_QUEUE_SQL, (limit,))


def count_wcl_fight_queue(connection, cursor):
    """How many queued fights the worker can still pick up."""
    return fetch_with_retry(connection, cursor, COUNT_WCL_FIGHT_QUEUE_SQL)[0][0]


def record_wcl_fight_attempt(connection, cursor, report_code, fight_id, error=None):
    """Counts a failed attempt and keeps its error, cut to the column width. Does not commit."""
    execute_with_retry(connection, cursor, RECORD_WCL_FIGHT_ATTEMPT_SQL,
                       (error[:512] if error else None, report_code, fight_id))


def fetch_wcl_crawl_state(connection, cursor):
    """[(dungeon_id, spec_id, last_swept_at, fresh_rows)], least recently swept first. A
    (dungeon, spec) never swept has no row."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_CRAWL_STATE_SQL)


def update_wcl_crawl_state(connection, cursor, dungeon_id, spec_id, fresh_rows):
    """Stamps a sweep of (dungeon_id, spec_id) at the current UTC time. Does not commit."""
    execute_with_retry(connection, cursor, UPSERT_WCL_CRAWL_STATE_SQL, (dungeon_id, spec_id, fresh_rows))


# Page reads of the nightly aggregated_wcl_* tables (sp_agg_wcl_pulls, sp_agg_wcl_cooldowns).

FETCH_WCL_DUNGEON_PULLS_SQL = """
SELECT pull_key, family_key, encounter_id, pulls, duration_ms_sum, pulls_with_death, deaths, lusts
FROM Mythistone.aggregated_wcl_pull
WHERE dungeon_id = %s
ORDER BY pulls DESC, pull_key
"""

FETCH_WCL_DUNGEON_DEATHS_SQL = """
SELECT family_key, killing_spell_id, killer_npc_id, deaths
FROM Mythistone.aggregated_wcl_pull_death
WHERE dungeon_id = %s
ORDER BY deaths DESC, family_key, killing_spell_id, killer_npc_id
"""

FETCH_WCL_DUNGEON_LUST_SQL = """
SELECT family_key, time_bin, hp_bin, prev_spell_id, prev_npc_id, n
FROM Mythistone.aggregated_wcl_lust
WHERE dungeon_id = %s
ORDER BY family_key, time_bin, hp_bin, prev_spell_id, prev_npc_id
"""

FETCH_WCL_DUNGEON_ENEMY_SPELLS_SQL = """
SELECT encounter_id, npc_id, spell_id, casts, mobs_casting
FROM Mythistone.aggregated_wcl_enemy_spell
WHERE dungeon_id = %s
ORDER BY encounter_id, npc_id, spell_id
"""

FETCH_WCL_DUNGEON_ENEMY_TIMINGS_SQL = """
SELECT encounter_id, npc_id, spell_id, kind, `bin`, n
FROM Mythistone.aggregated_wcl_enemy_spell_timing
WHERE dungeon_id = %s
ORDER BY encounter_id, npc_id, spell_id, kind, `bin`
"""

FETCH_WCL_DUNGEON_NPCS_SQL = """
SELECT npc_id, mobs_engaged, alive_ms_sum
FROM Mythistone.aggregated_wcl_npc
WHERE dungeon_id = %s
ORDER BY npc_id
"""

FETCH_WCL_DUNGEON_EXAMPLES_SQL = """
SELECT family_key, pull_key, spell_id, report_code, fight_id, pull_start_ms, pull_end_ms, keystone_level,
       wcl_pull_id, isolated
FROM Mythistone.aggregated_wcl_example_log
WHERE dungeon_id = %s AND spec_id = 0
ORDER BY family_key, pull_key, spell_id
"""

FETCH_WCL_SPEC_COOLDOWNS_SQL = """
SELECT dungeon_id, family_key, spell_id, casts, players_casting
FROM Mythistone.aggregated_wcl_spec_cd
WHERE spec_id = %s
ORDER BY dungeon_id, family_key, spell_id
"""

FETCH_WCL_SPEC_PULLS_SQL = """
SELECT dungeon_id, family_key, player_pulls
FROM Mythistone.aggregated_wcl_spec_pull
WHERE spec_id = %s
ORDER BY dungeon_id, family_key
"""

FETCH_WCL_SPEC_EXAMPLES_SQL = """
SELECT dungeon_id, family_key, spell_id, report_code, fight_id, pull_start_ms, pull_end_ms, keystone_level,
       wcl_pull_id
FROM Mythistone.aggregated_wcl_example_log
WHERE spec_id = %s
ORDER BY dungeon_id, family_key, spell_id
"""

FETCH_WCL_DUNGEON_INTERRUPTS_SQL = """
SELECT encounter_id, npc_id, spell_id, interrupts
FROM Mythistone.aggregated_wcl_enemy_spell_interrupt
WHERE dungeon_id = %s
ORDER BY encounter_id, npc_id, spell_id
"""

# Same window start as sp_agg_wcl_pulls, so the count matches the aggregates it divides.
FETCH_WCL_DUNGEON_LOGGED_RUNS_SQL = """
SELECT COUNT(*) AS logged_runs
FROM Mythistone.wcl_processed_runs
WHERE dungeon_id = %s AND status = 'done'
  AND run_start_ms >= TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', UTC_DATE() - INTERVAL 13 DAY) * 1000
"""

FETCH_WCL_SPEC_RELATIONS_SQL = """
SELECT dungeon_id, family_key, spell_id, enemy_spell_id, enemy_npc_id, n, offset_s_sum, abs_offset_s_sum
FROM Mythistone.aggregated_wcl_spec_cd_relation
WHERE spec_id = %s
ORDER BY dungeon_id, family_key, spell_id, enemy_spell_id, enemy_npc_id
"""

FETCH_WCL_SPEC_USAGE_SQL = """
SELECT dungeon_id, family_key, spell_id, players_casting, casts_sum, possible_sum, first_use_s_sum
FROM Mythistone.aggregated_wcl_spec_cd_usage
WHERE spec_id = %s
ORDER BY dungeon_id, family_key, spell_id
"""

FETCH_WCL_SPEC_TARGETS_SQL = """
SELECT dungeon_id, family_key, spell_id, target_npc_id, n
FROM Mythistone.aggregated_wcl_spec_cd_target
WHERE spec_id = %s
ORDER BY dungeon_id, family_key, spell_id, target_npc_id
"""

FETCH_WCL_OBSERVED_ENEMY_SPELL_IDS_SQL = """
SELECT spell_id FROM Mythistone.aggregated_wcl_enemy_spell WHERE spell_id > 0
UNION
SELECT killing_spell_id FROM Mythistone.aggregated_wcl_pull_death WHERE killing_spell_id > 0
UNION
SELECT prev_spell_id FROM Mythistone.aggregated_wcl_lust WHERE prev_spell_id > 0
UNION
SELECT enemy_spell_id FROM Mythistone.aggregated_wcl_spec_cd_relation WHERE enemy_spell_id > 0
UNION
SELECT spell_id FROM Mythistone.aggregated_wcl_enemy_spell_interrupt WHERE spell_id > 0
ORDER BY 1
"""


def fetch_wcl_dungeon_pulls(connection, cursor, dungeon_id):
    """[(pull_key, family_key, encounter_id, pulls, duration_ms_sum, pulls_with_death, deaths,
    lusts)], most pulled first. pull_key joins the route pull_sig."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_PULLS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_deaths(connection, cursor, dungeon_id):
    """[(family_key, killing_spell_id, killer_npc_id, deaths)], most deaths first. 0 ids mean the
    log named no killer."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_DEATHS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_lust(connection, cursor, dungeon_id):
    """[(family_key, time_bin, hp_bin, prev_spell_id, prev_npc_id, n)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_LUST_SQL, (dungeon_id,))


def fetch_wcl_dungeon_enemy_spells(connection, cursor, dungeon_id):
    """[(encounter_id, npc_id, spell_id, casts, mobs_casting)]. encounter_id 0 is trash."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_ENEMY_SPELLS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_enemy_timings(connection, cursor, dungeon_id):
    """[(encounter_id, npc_id, spell_id, kind, bin, n)], kind one of 'first', 'recast', 'fight',
    'death' (whole seconds from the cast to the caster's death, 30 meaning 30 or more)."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_ENEMY_TIMINGS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_npcs(connection, cursor, dungeon_id):
    """[(npc_id, mobs_engaged, alive_ms_sum)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_NPCS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_examples(connection, cursor, dungeon_id):
    """The spec-less example logs, one per exact composition: [(family_key, pull_key, spell_id,
    report_code, fight_id, pull_start_ms, pull_end_ms, keystone_level, wcl_pull_id, isolated)].
    spell_id 0 is the pull itself, otherwise the lust spell. wcl_pull_id None means a row collected
    before the id was stored. isolated 1 means no other pull overlapped it."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_EXAMPLES_SQL, (dungeon_id,))


def fetch_wcl_dungeon_interrupts(connection, cursor, dungeon_id):
    """[(encounter_id, npc_id, spell_id, interrupts)]. encounter_id 0 is trash."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_INTERRUPTS_SQL, (dungeon_id,))


def fetch_wcl_dungeon_logged_runs(connection, cursor, dungeon_id):
    """[(logged_runs,)], always one row: the dungeon's fully processed runs of the 14 day window,
    the denominator of average deaths per run."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_DUNGEON_LOGGED_RUNS_SQL, (dungeon_id,))


def fetch_wcl_spec_relations(connection, cursor, spec_id):
    """[(dungeon_id, family_key, spell_id, enemy_spell_id, enemy_npc_id, n, offset_s_sum,
    abs_offset_s_sum)]. offset_s_sum: seconds from the enemy cast to the press, negative when the
    press came first."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_RELATIONS_SQL, (spec_id,))


def fetch_wcl_spec_usage(connection, cursor, spec_id):
    """[(dungeon_id, family_key, spell_id, players_casting, casts_sum, possible_sum, first_use_s_sum)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_USAGE_SQL, (spec_id,))


def fetch_wcl_spec_targets(connection, cursor, spec_id):
    """[(dungeon_id, family_key, spell_id, target_npc_id, n)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_TARGETS_SQL, (spec_id,))


def fetch_wcl_spec_cooldowns(connection, cursor, spec_id):
    """[(dungeon_id, family_key, spell_id, casts, players_casting)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_COOLDOWNS_SQL, (spec_id,))


def fetch_wcl_spec_pulls(connection, cursor, spec_id):
    """[(dungeon_id, family_key, player_pulls)]."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_PULLS_SQL, (spec_id,))


def fetch_wcl_spec_examples(connection, cursor, spec_id):
    """[(dungeon_id, family_key, spell_id, report_code, fight_id, pull_start_ms, pull_end_ms,
    keystone_level, wcl_pull_id)]. wcl_pull_id None means a row collected before the id was stored."""
    return fetch_with_retry(connection, cursor, FETCH_WCL_SPEC_EXAMPLES_SQL, (spec_id,))


def fetch_wcl_observed_enemy_spell_ids(connection, cursor):
    """Sorted ids of every enemy spell the aggregated logs can name on a page."""
    return [row[0] for row in fetch_with_retry(connection, cursor, FETCH_WCL_OBSERVED_ENEMY_SPELL_IDS_SQL)]
