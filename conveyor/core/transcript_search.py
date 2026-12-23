"""Full-text and LIKE search over stored session transcripts."""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Callable

_SNIPPET_MAX_CHARS = 200
# Rows one search statement may read; keeps a mostly-filtered search bounded.
_MAX_SEARCH_SCAN_ROWS = 20_000
_SEARCH_SCAN_BATCH = 500
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_supervisor_worktree_session(
    session_id: str | None,
    source_chat_id: str | None,
    session_channel: str | None,
) -> bool:
    sid = str(session_id or "")
    chat_id = str(source_chat_id or "")
    ch = str(session_channel or "")
    return (
        sid.startswith("supwt-")
        or ":supwt-" in sid
        or chat_id.startswith("supwt-")
        or ch.startswith("supwt")
        or ch == "supervisor"
    )


def _extract_operator_id(session_id: str | None, row_operator_id: str | None) -> str | None:
    if row_operator_id:
        return str(row_operator_id)
    parts = str(session_id or "").split(":", 2)
    if len(parts) == 3 and parts[0] and parts[1] and parts[2]:
        return parts[1]
    return None


def _make_snippet(content: str, query: str, terms: list[str], max_chars: int = _SNIPPET_MAX_CHARS) -> str:
    clean = re.sub(r"\s+", " ", content or "").strip()
    if len(clean) <= max_chars:
        return clean
    low = clean.lower()
    needle = (query or "").strip().lower()
    hit_pos = low.find(needle) if needle else -1
    hit_len = len(needle) if hit_pos >= 0 else 0
    if hit_pos < 0:
        for term in terms:
            t_low = term.lower()
            if not t_low:
                continue
            pos = low.find(t_low)
            if pos >= 0:
                hit_pos = pos
                hit_len = len(t_low)
                break
    if hit_pos < 0:
        return clean[: max_chars - 1].rstrip() + "…"
    center = hit_pos + hit_len // 2
    window = max_chars - 2
    start = max(0, center - window // 2)
    end = min(len(clean), start + window)
    if end == len(clean):
        start = max(0, end - (max_chars - 1 if start > 0 else max_chars))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    budget = max_chars - len(prefix) - len(suffix)
    excerpt = clean[start : start + budget]
    return (prefix + excerpt + suffix)[:max_chars]


class TranscriptSearchMixin:
    @staticmethod
    def _session_matches_filters(
        row: sqlite3.Row,
        *,
        channel: str | None,
        include_archived: bool,
        operator_id: str | set[str | None] | tuple[str | None, ...] | frozenset[str | None] | None,
    ) -> bool:
        if not include_archived and int(row["archived"] or 0) != 0:
            return False
        session_id = str(row["session_id"] or "")
        source_chat_id = row["source_chat_id"]
        row_channel = row["channel"]
        is_supwt = _is_supervisor_worktree_session(session_id, source_chat_id, row_channel)
        req_channel = (channel or "").strip() or None
        wants_supwt = bool(req_channel and (req_channel.startswith("supwt") or req_channel == "supervisor"))
        if not wants_supwt:
            if is_supwt:
                return False
            if req_channel is not None:
                if row_channel != req_channel and not (row_channel is None and session_id.startswith(f"{req_channel}:")):
                    return False
        else:
            if not is_supwt:
                return False
            if req_channel not in ("supwt", "supwt-", "supervisor"):
                if (
                    row_channel != req_channel
                    and source_chat_id != req_channel
                    and session_id != req_channel
                    and not session_id.endswith(f":{req_channel}")
                ):
                    return False

        row_op = _extract_operator_id(session_id, row["operator_id"])
        if operator_id is None:
            if row_op and row_op.startswith("import:"):
                return False
            return True
        if isinstance(operator_id, str):
            return row_op == operator_id
        return row_op in operator_id

    @staticmethod
    def _supwt_sql(alias_s: str, alias_m: str) -> str:
        """SQL form of _is_supervisor_worktree_session, prefix tests included.

        substr rather than LIKE: LIKE folds ASCII case, and this must not
        exclude a row the Python filter accepts.
        """
        return (
            f"(substr({alias_m}.session_id, 1, 6) = 'supwt-'"
            f" OR instr({alias_m}.session_id, ':supwt-') > 0"
            f" OR substr(COALESCE({alias_s}.source_chat_id, ''), 1, 6) = 'supwt-'"
            f" OR substr(COALESCE({alias_s}.channel, ''), 1, 5) = 'supwt'"
            f" OR COALESCE({alias_s}.channel, '') = 'supervisor')"
        )

    @staticmethod
    def _search_where_sql(
        channel: str | None,
        include_archived: bool,
        operator_id: str | set[str | None] | tuple[str | None, ...] | frozenset[str | None] | None,
    ) -> tuple[str, list[Any]]:
        """WHERE terms that mirror _session_matches_filters for the plain cases.

        The Python filter still runs on every row; these only keep hidden rows
        from being scanned. Rows whose session row is missing (LEFT JOIN) keep
        their channel and operator in the session id, so they are never
        excluded here.
        """
        clauses: list[str] = []
        params: list[Any] = []
        # Every comparison below is case sensitive, like the Python filter.
        if not include_archived:
            clauses.append("COALESCE(s.archived, 0) = 0")
        req_channel = (channel or "").strip() or None
        wants_supwt = bool(req_channel and (req_channel.startswith("supwt") or req_channel == "supervisor"))
        if not wants_supwt:
            clauses.append(f"NOT {TranscriptSearchMixin._supwt_sql('s', 'm')}")
            if req_channel is not None:
                clauses.append(
                    "(s.channel = ? OR (s.channel IS NULL AND substr(m.session_id, 1, ?) = ?))"
                )
                params.extend([req_channel, len(req_channel) + 1, f"{req_channel}:"])
        else:
            clauses.append(TranscriptSearchMixin._supwt_sql("s", "m"))
            if req_channel not in ("supwt", "supwt-", "supervisor"):
                clauses.append(
                    "(s.channel = ? OR s.source_chat_id = ? OR m.session_id = ?"
                    " OR substr(m.session_id, -? ) = ?)"
                )
                params.extend([req_channel, req_channel, req_channel, len(req_channel) + 1, f":{req_channel}"])
        if operator_id is not None:
            # A None in the set accepts rows without an operator, so no row can be dropped here.
            ops = [operator_id] if isinstance(operator_id, str) else list(operator_id)
            known_ops = [op for op in ops if op is not None]
            if len(known_ops) == len(ops) and known_ops:
                placeholders = ",".join("?" for _ in known_ops)
                clauses.append(
                    f"(s.operator_id IN ({placeholders}) OR s.operator_id IS NULL OR s.operator_id = '')"
                )
                params.extend(known_ops)
        return (" AND ".join(clauses) if clauses else "1=1"), params

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        channel: str | None = None,
        include_archived: bool = False,
        operator_id: str | set[str | None] | tuple[str | None, ...] | frozenset[str | None] | None = None,
    ) -> list[dict[str, Any]]:
        from conveyor.core import transcript_store
        needle = (query or "").strip()[:200]
        if not needle:
            return []
        capped_limit = min(max(1, int(limit)), 200)
        ws_tokens = [t for t in re.split(r"\s+", needle) if t]
        fts_tokens = [t for t in re.findall(r"\w+", needle) if t]
        from personal_tools.long_term_memory import search_terms
        extra_terms = search_terms(needle)
        all_terms = list(dict.fromkeys([*ws_tokens, *extra_terms]))[:16] or [needle]
        has_cjk = _has_cjk(needle)
        use_fts = bool(self._fts_available and transcript_store._FTS5_AVAILABLE and not has_cjk and fts_tokens)

        candidates: dict[str, tuple[sqlite3.Row, float]] = {}
        fetch_cap = max(60, capped_limit * 6)
        where_sql, where_params = self._search_where_sql(channel, include_archived, operator_id)
        conn = self._connect()

        def read_rows(sql: str, params: list[Any], accept: Callable[[sqlite3.Row], None]) -> None:
            """Read one ordered scan until enough rows survive the filters.

            The statement runs once and is iterated: paging it with a growing
            OFFSET re-ran the whole match, join and sort per page, which grows
            quadratically with the number of matching rows. Rejected rows still
            count against the scan cap so a nearly all-hidden table stays bounded.
            """
            cursor = conn.execute(sql, params)
            examined = 0
            try:
                while len(candidates) < fetch_cap and examined < _MAX_SEARCH_SCAN_ROWS:
                    rows = cursor.fetchmany(min(_SEARCH_SCAN_BATCH, _MAX_SEARCH_SCAN_ROWS - examined))
                    if not rows:
                        return
                    examined += len(rows)
                    for row in rows:
                        accept(row)
            finally:
                cursor.close()

        try:
            if use_fts:
                try:
                    fts_expr = " OR ".join('"' + tok.replace('"', '""') + '"' for tok in fts_tokens[:16])

                    def accept_fts(r: sqlite3.Row) -> None:
                        if not self._session_matches_filters(
                            r,
                            channel=channel,
                            include_archived=include_archived,
                            operator_id=operator_id,
                        ):
                            return
                        raw_bm25 = float(r["raw_bm25"] or 0.0)
                        candidates[str(r["message_id"])] = (r, max(0.001, -raw_bm25))

                    read_rows(
                        f"""SELECT m.id AS message_id,
                                  m.session_id AS session_id,
                                  m.role AS role,
                                  m.content AS content,
                                  m.created_at AS created_at,
                                  COALESCE(s.title, 'New session') AS title,
                                  s.channel AS channel,
                                  COALESCE(s.archived, 0) AS archived,
                                  s.operator_id AS operator_id,
                                  s.source_chat_id AS source_chat_id,
                                  bm25(session_messages_fts) AS raw_bm25
                           FROM session_messages_fts f
                           JOIN session_messages m ON m.rowid = f.rowid
                           LEFT JOIN sessions s ON s.id = m.session_id
                           WHERE session_messages_fts MATCH ? AND {where_sql}
                           ORDER BY bm25(session_messages_fts) ASC, m.created_at DESC""",
                        [fts_expr, *where_params],
                        accept_fts,
                    )
                except sqlite3.OperationalError:
                    use_fts = False

            if not use_fts or not candidates:
                like_tokens = ws_tokens or [needle]
                predicates = " OR ".join("LOWER(m.content) LIKE LOWER(?) ESCAPE '\\'" for _ in like_tokens)
                like_args = [f"%{_escape_like(t)}%" for t in like_tokens]

                def accept_like(r: sqlite3.Row) -> None:
                    if self._session_matches_filters(
                        r,
                        channel=channel,
                        include_archived=include_archived,
                        operator_id=operator_id,
                    ):
                        candidates.setdefault(str(r["message_id"]), (r, 0.0))

                read_rows(
                    f"""SELECT m.id AS message_id,
                               m.session_id AS session_id,
                               m.role AS role,
                               m.content AS content,
                               m.created_at AS created_at,
                               COALESCE(s.title, 'New session') AS title,
                               s.channel AS channel,
                               COALESCE(s.archived, 0) AS archived,
                               s.operator_id AS operator_id,
                               s.source_chat_id AS source_chat_id
                        FROM session_messages m
                        LEFT JOIN sessions s ON s.id = m.session_id
                        WHERE ({predicates}) AND {where_sql}
                        ORDER BY m.created_at DESC, m.id DESC""",
                    [*like_args, *where_params],
                    accept_like,
                )

                if not candidates and has_cjk and extra_terms:
                    cjk_terms = extra_terms[:12]
                    predicates = " OR ".join("LOWER(m.content) LIKE LOWER(?) ESCAPE '\\'" for _ in cjk_terms)
                    like_args = [f"%{_escape_like(t)}%" for t in cjk_terms]
                    min_hits = 1 if len(cjk_terms) == 1 else 2

                    def accept_cjk(r: sqlite3.Row) -> None:
                        if not self._session_matches_filters(
                            r,
                            channel=channel,
                            include_archived=include_archived,
                            operator_id=operator_id,
                        ):
                            return
                        low_text = str(r["content"] or "").lower()
                        if sum(1 for t in cjk_terms if t.lower() in low_text) >= min_hits:
                            candidates.setdefault(str(r["message_id"]), (r, 0.0))

                    read_rows(
                        f"""SELECT m.id AS message_id,
                                   m.session_id AS session_id,
                                   m.role AS role,
                                   m.content AS content,
                                   m.created_at AS created_at,
                                   COALESCE(s.title, 'New session') AS title,
                                   s.channel AS channel,
                                   COALESCE(s.archived, 0) AS archived,
                                   s.operator_id AS operator_id,
                                   s.source_chat_id AS source_chat_id
                            FROM session_messages m
                            LEFT JOIN sessions s ON s.id = m.session_id
                            WHERE ({predicates}) AND {where_sql}
                            ORDER BY m.created_at DESC, m.id DESC""",
                        [*like_args, *where_params],
                        accept_cjk,
                    )
        finally:
            conn.close()

        low_needle = needle.lower()
        results: list[dict[str, Any]] = []
        for row, fts_score in candidates.values():
            content = str(row["content"] or "")
            low_content = content.lower()
            exact_boost = 10.0 if low_needle in low_content else 0.0
            token_hits = sum(2.0 for t in ws_tokens if t.lower() in low_content)
            term_hits = sum(1.0 for t in all_terms if t.lower() in low_content)
            score = round(exact_boost + token_hits + term_hits + fts_score, 6)
            if score <= 0.0:
                score = 0.001
            channel_val = row["channel"]
            if channel_val is None:
                parts = str(row["session_id"] or "").split(":", 2)
                if len(parts) == 3 and parts[0]:
                    channel_val = parts[0]
            results.append(
                {
                    "session_id": str(row["session_id"]),
                    "title": str(row["title"] or "New session"),
                    "channel": channel_val,
                    "created_at": str(row["created_at"]),
                    "message_id": str(row["message_id"]),
                    "role": str(row["role"]),
                    "snippet": _make_snippet(content, needle, all_terms, _SNIPPET_MAX_CHARS),
                    "score": score,
                }
            )
        results.sort(
            key=lambda item: (item["score"], item["created_at"], item["message_id"]),
            reverse=True,
        )
        return results[:capped_limit]
