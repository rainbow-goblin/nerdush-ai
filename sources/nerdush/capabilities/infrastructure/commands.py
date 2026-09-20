"""Explicit slash aliases become ordinary intent contracts inside understanding."""

from nerdush.contracts.base import JsonObject, canonical_json, strict_json
from nerdush.contracts.identity import Problem
from nerdush.contracts.intent import ActionRequest, FollowUp, IntentResolution
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import UnderstandingResult

from .livestatus import LivestatusError
from .query import Query
from .rendering import critical_notice

COMMANDS = frozenset({'live_summary', 'live_host', 'live_crit', 'infra_query'})
FAST_COMMANDS = frozenset({'live_crit'})
TURN_COMMANDS = COMMANDS - FAST_COMMANDS


async def fast_command(command, argument, language, domain):
    """Run literal read-only operator commands without model/memory admission."""
    if command != 'live_crit':
        raise ValueError('fast_command_not_registered')
    names = tuple(domain.assets)
    if argument:
        matches = tuple(t.canonical_name for t in domain.hosts
                        if argument in (t.canonical_name, *domain.assets[t.canonical_name].aliases))
        if len(matches) != 1:
            return critical_notice(None, language, problem='target')
        names = matches
    try:
        value = await domain.checkmk.read('critical', names)
    except (LivestatusError, ValueError, OSError, TimeoutError):
        return critical_notice(None, language, problem='source')
    return critical_notice(value, language)


def command_intent(turn, domain):
    parts = turn.user_text.split(maxsplit=1)
    command = parts[0].split('@', 1)[0].lstrip('/').lower()
    if not turn.user_text.startswith('/') or command not in COMMANDS:
        return None
    argument = parts[1].strip() if len(parts) == 2 else ''
    targets, actions, obligations, problem = (domain.fleet,), (), (), None
    if command == 'infra_query':
        try:
            options = strict_json(argument)
            if not isinstance(options,dict) or 'selector' in options:
                raise ValueError('invalid_query')
            query = Query.model_validate_json(canonical_json({'selector':domain.fleet.target_id,**options}))
            actions = (ActionRequest(action_id='infrastructure.query',arguments=JsonObject.from_value(
                'infrastructure.query/v1',query.model_dump(mode='json'))),)
        except (ValueError,TypeError):
            problem = Problem(code='command_query_invalid',message='Provide a valid infrastructure query JSON object.')
            targets = ()
    elif command == 'live_host' or command == 'live_crit' and argument:
        targets = tuple(t for t in domain.hosts if argument in (t.canonical_name, *domain.assets[t.canonical_name].aliases))
        if len(targets) != 1:
            problem = Problem(code='command_target_unresolved', message='Specify one verified host.')
            targets = ()
        else:
            actions = (ActionRequest(action_id='monitoring.host_status' if command == 'live_host' else 'monitoring.host_critical_report', arguments=JsonObject.from_value(
                'infrastructure.host/v1', {'host': targets[0].canonical_name})),)
    elif argument:
        problem = Problem(code='command_arguments_unsupported', message='This command takes no arguments.')
        targets = ()
    elif command == 'live_summary':
        actions = (ActionRequest(action_id='monitoring.monitoring_summary', arguments=JsonObject.from_value('infrastructure.empty/v1', {})),)
    else:
        # Registered action without an NLP dataset; still uses the action executor.
        actions = (ActionRequest(action_id='monitoring.critical_report', arguments=JsonObject.from_value('infrastructure.empty/v1', {})),)
    value = IntentResolution(turn_id=turn.turn_id, scope=turn.scope, input_digest=turn.fingerprint(), source='explicit', follow_up=FollowUp(mode='standalone'),
        status='ambiguous' if problem else 'resolved', kind='clarification' if problem else 'action',
        objective=turn.user_text, confidence=1.0, targets=targets, actions=actions,
        obligations=obligations, output=OutputPolicy(language=turn.language), problems=(problem,) if problem else ())
    return UnderstandingResult(analysis=None, adaptive_used=False, intent=value)
