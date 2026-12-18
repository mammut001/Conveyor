"""Authenticated conversation picker; transport identity remains Web-only."""
from __future__ import annotations

from datetime import datetime, timezone
from http import HTTPStatus
from urllib.parse import urlparse

from channel.types import InboundMessage
from conveyor.agents import agent_conversations as conversations
from conveyor.core.transcript_store import get_transcript_store


def _entry(handler, agent_id):
    from conveyor.agents import agents
    settings = getattr(handler.server.control, 'settings', None)
    if not conversations.enabled(settings):
        raise LookupError('not found')
    agent = agents.AgentStore(settings).get(agent_id)
    if not agent or agent['archived']:
        raise LookupError('not found')
    return settings, InboundMessage(channel='web', operator_id=agents.WEB_OPERATOR,
        chat_id=agents.chat_id_for(agent_id), message_id=None, text='', chat_type='p2p')


def _public(settings, row):
    # UTC ISO 8601 times like the transcript's; last_activity is the newest
    # message, or created_at while the conversation is still empty.
    session_id = conversations.transcript_id(row)
    created = datetime.fromtimestamp(row['created_at'], timezone.utc).isoformat(
        timespec='microseconds').replace('+00:00', 'Z')
    last = get_transcript_store(settings).last_message(session_id)
    return {'id': row['id'], 'title': row['title'], 'origin_channel': row['origin_channel'],
            'session_id': session_id, 'created_at': created,
            'last_activity': (last or {}).get('created_at') or created}


def conversation_status(session, waiting, session_id):
    """Same words as an agent row: waiting, working, or idle. Per this conversation."""
    latest = (session or {}).get('latest_job') or {}
    if session_id in waiting:
        return 'waiting'
    if latest.get('state') in ('running', 'queued'):
        return 'working'
    return 'idle'


def _preview(control, settings, session_id):
    """Newest real exchange, redacted. A failure stays a red dot, not the preview line."""
    from conveyor.core.redaction import redact_text
    from conveyor.web.web_control import _hidden_from_preview, _is_failure_row

    store = get_transcript_store(settings)
    last = store.last_message(session_id)
    last_failed = bool(last) and _is_failure_row(last)
    readable = last
    if last and _hidden_from_preview(last):
        readable = control._readable_message(session_id) if hasattr(control, '_readable_message') else None
    preview = ' '.join(redact_text(str((readable or {}).get('content') or '')).split())[:160]
    return preview, last_failed


def list_recent(handler):
    """Every visible conversation, newest activity first. Read-only."""
    settings = getattr(handler.server.control, 'settings', None)
    if not conversations.enabled(settings):
        handler._json(HTTPStatus.NOT_FOUND, {'error': 'conversation unavailable'})
        return
    from conveyor.agents import agents
    if not agents.enabled(settings):
        handler._json(HTTPStatus.OK, {'conversations': []})
        return
    control = handler.server.control
    try:
        sessions = {str(item.get('id')): item for item in control.list_sessions(200, with_refinements=False)}
        waiting = {str(item.get('session_id') or '') for item in control.list_approvals()}
    except Exception:
        sessions, waiting = {}, set()
    rows = []
    for agent in agents.AgentStore(settings).list():
        if agent.get('archived'):
            continue
        try:
            _, msg = _entry(handler, agent['id'])
            convs = conversations.list_for_entry(settings, msg)
        except (ValueError, PermissionError, LookupError):
            continue
        for row in convs:
            public = _public(settings, row)
            session_id = public['session_id']
            preview, last_failed = _preview(control, settings, session_id)
            public.update({
                'agent_id': agent['id'],
                'agent_name': agent.get('name') or '',
                'agent_color': agent.get('color') or '',
                'workspace_path': agent.get('workspace_path') or '',
                'preview': preview,
                'status': conversation_status(sessions.get(session_id), waiting, session_id),
                'last_failed': last_failed,
                'is_root': conversations.is_root(row),
            })
            rows.append(public)
    rows.sort(key=lambda item: (item.get('last_activity') or '', item.get('id') or ''), reverse=True)
    handler._json(HTTPStatus.OK, {'conversations': rows})


def get(handler, query):
    try:
        settings, msg = _entry(handler, (query.get('agent_id') or [''])[0])
        rows = conversations.list_for_entry(settings, msg)
        handler._json(HTTPStatus.OK, {'conversations': [_public(settings, row) for row in rows]})
    except (ValueError, PermissionError, LookupError):
        handler._json(HTTPStatus.NOT_FOUND, {'error': 'conversation unavailable'})


def _origin_denied(handler):
    origin = handler.headers.get('Origin', '')
    host = handler.headers.get('Host', '')
    return (handler.headers.get('Sec-Fetch-Site', '') in ('cross-site', 'same-site')
            or (origin and urlparse(origin).hostname != host.split(':')[0])
            or handler.headers.get('X-Requested-With') != 'XMLHttpRequest'
            or 'application/json' not in handler.headers.get('Content-Type', '').lower())


def _grouped_items(body):
    items = body.get('items') if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) > 200:
        raise ValueError('invalid request')
    order = []
    grouped = {}
    for item in items:
        agent_id = item.get('agent_id') if isinstance(item, dict) else None
        cid = item.get('id') if isinstance(item, dict) else None
        if not isinstance(agent_id, str) or not isinstance(cid, str) or not agent_id or not cid:
            raise ValueError('invalid request')
        if agent_id not in grouped:
            order.append(agent_id)
            grouped[agent_id] = []
        grouped[agent_id].append(cid)
    return [(agent_id, grouped[agent_id]) for agent_id in order]


def _mutate(handler, body, action, key):
    if _origin_denied(handler):
        handler._json(HTTPStatus.FORBIDDEN, {'error': 'origin or request denied'})
        return
    try:
        groups = _grouped_items(body)
    except ValueError:
        handler._json(HTTPStatus.BAD_REQUEST, {'error': 'invalid request'})
        return
    done = []
    skipped = []
    for agent_id, ids in groups:
        try:
            settings, _msg = _entry(handler, agent_id)
        except (ValueError, PermissionError, LookupError):
            skipped.extend({'id': cid, 'reason': 'not_found'} for cid in ids)
            continue
        result = action(settings, agent_id, ids)
        done.extend(result[key])
        skipped.extend(result['skipped'])
    handler._json(HTTPStatus.OK, {key: done, 'skipped': skipped})


def post(handler, body):
    if _origin_denied(handler):
        handler._json(HTTPStatus.FORBIDDEN, {'error': 'origin or request denied'})
        return
    try:
        if not isinstance(body.get('agent_id'), str) or not isinstance(body.get('title', ''), str):
            raise ValueError('invalid request')
        settings, msg = _entry(handler, body['agent_id'])
        row = conversations.new(settings, msg, body.get('title') or 'Web 新话题')
        handler._json(HTTPStatus.CREATED, {'conversation': _public(settings, row)})
    except (ValueError, PermissionError, LookupError):
        handler._json(HTTPStatus.NOT_FOUND, {'error': 'conversation unavailable'})


def archive(handler, body):
    _mutate(handler, body, conversations.archive, 'archived')


def unarchive(handler, body):
    _mutate(handler, body, conversations.unarchive, 'unarchived')
