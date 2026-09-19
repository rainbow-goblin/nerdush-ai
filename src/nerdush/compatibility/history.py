"""Offline V1 export conversion. Historical text never becomes a V2 live L1 turn."""

from datetime import datetime, timezone

from nerdush.contracts.base import canonical_json, digest
from nerdush.contracts.knowledge import DocumentAccess, KnowledgeDocument


def documents(export, *, tenant_id, access, now):
    access = access if isinstance(access,DocumentAccess) else DocumentAccess.model_validate_json(canonical_json(access))
    if access.audience != 'actors' or not access.actor_ids:
        raise ValueError('legacy_history_requires_explicit_actor_acl')
    if (not isinstance(export,dict) or set(export) != {'schema_id','tenant_id','exported_at','incidents','sessions'}
            or export['schema_id'] != 'nerdush.legacy-export/v1' or export['tenant_id'] != tenant_id):
        raise ValueError('legacy_export_scope_or_schema_mismatch')
    checked = datetime.fromisoformat(export['exported_at'])
    if checked.tzinfo is None or checked > now:
        raise ValueError('legacy_export_timestamp_invalid')
    result = []
    def document(source,identifier,title,raw,updated):
        if updated > checked:
            raise ValueError('legacy_record_after_export')
        result.append(KnowledgeDocument(tenant_id=tenant_id,source_id=source,document_id=identifier,
            revision=digest([raw,export['exported_at'],access.model_dump(mode='json')]),title=title,
            uri='nerdush-history://'+source+'/'+identifier,language='und',text=canonical_json(raw),
            authority='historical_record',access=access,updated_at=updated,checked_at=checked))
    for record in export['incidents']:
        confirmations = [event for event in record.get('timeline',()) if event.get('actor')=='human' and event.get('event')=='resolution_confirmed']
        if record.get('status') != 'confirmed' or not confirmations or not record.get('problem') or not record.get('resolution'):
            raise ValueError('legacy_incident_not_confirmed')
        updated = datetime.fromtimestamp(max(event['timestamp'] for event in confirmations),timezone.utc)
        document('knowledge.incidents','legacy-incident:'+record['incident_id'],record['problem'],record,updated)
    for session in export['sessions']:
        if set(session) != {'session_id','messages'} or not session['messages']:
            raise ValueError('legacy_session_invalid')
        previous, ids, updated = 0, set(), None
        for message in session['messages']:
            if (set(message) != {'id','seq','role','content','created_at'} or
                    type(message['seq']) is not int or message['seq'] != previous+1 or message['id'] in ids or
                    message['role'] not in {'user','assistant'} or not isinstance(message['content'],str) or message['created_at'] is None):
                raise ValueError('legacy_session_sequence_invalid')
            created = datetime.fromtimestamp(message['created_at'],timezone.utc)
            if updated and created < updated:
                raise ValueError('legacy_session_time_regressed')
            updated, previous = created, message['seq']
            ids.add(message['id'])
        document('knowledge.history','legacy-session:'+session['session_id'],'Legacy session '+session['session_id'],session,updated)
    if len({(d.source_id,d.document_id) for d in result}) != len(result):
        raise ValueError('legacy_export_duplicate_record')
    return tuple(result)
