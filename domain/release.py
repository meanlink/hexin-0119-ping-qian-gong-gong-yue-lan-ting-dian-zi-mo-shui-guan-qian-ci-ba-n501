"""馆签发布与线上兜底。"""
from domain.inputs import fail, integer, one, one_or_none, rows, text


def publish_term(conn, body, role):
    release = text(body, 'release')
    node = text(body, 'node')
    fragment = text(body, 'fragment')
    epoch = integer(body, 'epoch', 1)
    label_version = integer(body, 'label_version', 1)
    fragment_version = integer(body, 'fragment_version', 1)
    readiness=live_shadow_gate(conn,{'node':node,'fragment':fragment},role)
    if (epoch,label_version,fragment_version)!=(readiness['epoch'],readiness['label_version'],readiness['fragment_version']):
        fail('Versions need new shadow samples',code='shadow_version')
    if not readiness['passed']:
        fail('One or more query treatments misrouted a shelf label',code='shadow_failed')

    row_id = conn.execute(
        'INSERT INTO releases (release, node, fragment, epoch, label_version, fragment_version) VALUES (?, ?, ?, ?, ?, ?)',
        (release, node, fragment, epoch, label_version, fragment_version,),
    ).lastrowid

    recorded = one(
        conn,
        'SELECT release, node, fragment, epoch, label_version, fragment_version FROM releases WHERE rowid=?',
        (row_id,),
    )
    return {**dict(recorded), 'row_id': row_id}



def release_record(conn, body, role):
    release = text(body, 'release')
    item = one(
        conn,
        'SELECT * FROM releases WHERE release=?',
        (release,),
        'Unknown releases reference',
    )

    return {
        **dict(item),
        'found': True,
    }



def release_history(conn, body, role):
    node = text(body, 'node')

    data = rows(
        conn,
        'SELECT release,fragment,epoch,state FROM releases WHERE node=? ORDER BY issued_at,release  LIMIT 100',
        (node,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def term_versions(conn, body, role):
    fragment = text(body, 'fragment')

    data = rows(
        conn,
        'SELECT release,epoch,label_version,fragment_version FROM releases WHERE fragment=? ORDER BY epoch,fragment_version  LIMIT 100',
        (fragment,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def node_rollback_alerts(conn, body, role):
    node = text(body, 'node')

    data = rows(
        conn,
        "SELECT release,fragment,state FROM releases WHERE node=? AND state='stale' ORDER BY fragment,release  LIMIT 100",
        (node,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def installed_branch_terms(conn, body, role):
    branch = text(body, 'branch')

    data = rows(
        conn,
        'SELECT r.release,r.fragment,n.branch FROM releases r JOIN nodes n USING(node) WHERE n.branch=? ORDER BY r.release  LIMIT 100',
        (branch,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def current_panel_publishers(conn, body, role):
    epoch = integer(body, 'epoch', 1)

    data = rows(
        conn,
        'SELECT node,count(*) publications FROM releases WHERE epoch=? GROUP BY node ORDER BY node  LIMIT 100',
        (epoch,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



from domain.shadow import live_shadow_gate
from domain.fragment import rank, normalize_utterance


def _persist_ticket(conn, node, language, heard, normalized, choice, request_key):
    if request_key is not None:
        previous = one_or_none(
            conn,
            'SELECT * FROM tickets WHERE node=? AND request_key=?',
            (node, request_key),
        )
        if previous is not None:
            return dict(previous), True
    row_id = conn.execute(
        """INSERT INTO tickets (ticket_no, node, request_key, language, heard_term,
           normalized_term, label, title, aisle, fragment, score)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ('pending', node, request_key, language, heard, normalized,
         choice['label'], choice['title'], choice['aisle'],
         choice['fragment'], choice['score']),
    ).lastrowid
    ticket_no = f'TK-{row_id:06d}'
    conn.execute('UPDATE tickets SET ticket_no=? WHERE rowid=?', (ticket_no, row_id))
    record = one(conn, 'SELECT * FROM tickets WHERE rowid=?', (row_id,))
    return dict(record), False


def terminal_search(conn,body,role,request_key=None):
    node=text(body,'node'); term=text(body,'term'); language=text(body,'language'); current=integer(body,'at')
    if request_key is not None and (not request_key.isascii() or not 1 <= len(request_key) <= 96):
        fail('Invalid idempotency key',400,'invalid_input')
    panel=one(conn,'SELECT * FROM nodes WHERE node=?',(node,))
    aisle=rows(conn,"SELECT aisle,title,label FROM labels WHERE node=? AND state='readable' ORDER BY aisle LIMIT 40",(node,))
    if panel['state']!='available' or not 0<=current-panel['heartbeat']<=15:
        return {'mode':'aisle_map','matches':aisle,'reason':'terminal_lag'}
    proofs=rows(conn,"SELECT * FROM releases WHERE node=? AND epoch=? AND state='serving'",(node,panel['epoch']))
    valid={(x['fragment'],x['fragment_version'],x['label_version']) for x in proofs}
    selected=[{'label':x['label'],'title':x['title'],'aisle':next(a['aisle'] for a in aisle if a['label']==x['label']),'fragment':x['fragment'],'score':x['score']} for x in rank(conn,node,term,language) if (x['fragment'],x['version'],x['label_version']) in valid]
    if not selected:
        return {'mode':'aisle_map','matches':aisle,'reason':'term_unpublished'}
    # The terminal lights exactly one panel; ties resolve by fragment order.
    choice=selected[0]
    normalized=normalize_utterance(term)
    ticket,replayed=_persist_ticket(conn,node,language,term,normalized,choice,request_key)
    return {
        'mode':'keyword',
        'matches':[choice],
        'reason':'live_release',
        'ticket':{
            'ticket_no':ticket['ticket_no'],
            'label':ticket['label'],
            'aisle':ticket['aisle'],
            'replayed':replayed,
        },
    }


def ticket_record(conn, body, role):
    ticket_no = text(body, 'ticket_no')
    ticket = one(
        conn,
        'SELECT * FROM tickets WHERE ticket_no=?',
        (ticket_no,),
        'Unknown ticket reference',
    )
    current = one_or_none(conn, 'SELECT state,aisle,title FROM labels WHERE label=?', (ticket['label'],))
    # The ticket keeps what was lit when the number was issued; the joined
    # label row reports whether that shelf has since been withdrawn.
    return {
        'ticket_no': ticket['ticket_no'],
        'node': ticket['node'],
        'language': ticket['language'],
        'heard_term': ticket['heard_term'],
        'normalized_term': ticket['normalized_term'],
        'issued': {
            'label': ticket['label'],
            'aisle': ticket['aisle'],
            'title': ticket['title'],
            'fragment': ticket['fragment'],
            'score': ticket['score'],
        },
        'current': None if current is None else {
            'state': current['state'],
            'aisle': current['aisle'],
            'title': current['title'],
            'withdrawn': current['state'] != 'readable',
        },
        'issued_at': ticket['issued_at'],
        'found': True,
    }


def expire(conn):
    conn.execute("""
        UPDATE releases SET state='stale' WHERE state='serving' AND EXISTS (
          SELECT 1 FROM fragments f JOIN labels l USING(label) JOIN nodes n USING(node)
          WHERE f.fragment=releases.fragment AND (f.state!='approved' OR l.state!='readable'
          OR n.state!='available' OR n.epoch!=releases.epoch OR l.version!=releases.label_version OR f.version!=releases.fragment_version))
    """)
