# 文件职责：为旧对话组装有界项目索引，为 V5 组装范围相关的正式资料快照。
import json
from backend.models.event import Event
from backend.service.project import rows, state


# 用会话 s、项目 pid 和 session_id 构建上下文；返回项目 JSON 文本及最近三轮消息，不修改项目。
def build_context(s, pid, session_id):
    project = state(s, pid)
    # Keep project context bounded. Full records are retrieved through tools.
    # 只注入前 150 条记录索引，避免把完整项目作为每轮模型上下文；截断标志交给模型判断是否继续查询。

    index = [{'id': r['id'], 'kind': r['kind'], 'title': r['data']['title'],
              'status': r['data']['status']} for r in project['records'][:150]]
    context = {'project': project['name'], 'revision': project['revision'],
               'index': index, 'index_truncated': len(project['records']) > 150,
               'totals': project['totals'], 'planning_summary': project['planning_summary'],
               'task_boundary': '任务统一在项目日程维护；旧records中的task仅为历史，不代表当前日程，禁止新增或修改。'}
    sessions = sorted((e for e in rows(s, Event, pid) if e.type == 'chat'
                       and e.data.get('session_id') == session_id), key=lambda e: e.created_at)
    messages = []

    # 只恢复当前 session_id 的最近三轮对话，其他会话不进入本轮历史。
    for event in sessions[-3:]:
        messages.extend([{'role': 'user', 'content': event.data['message']},
                         {'role': 'assistant', 'content': event.data['answer']}])
    return json.dumps(context, ensure_ascii=False), messages


# 组装 V5 步骤所需的正式资料快照；只保留范围相关的有界字段，不灌入整套项目事实。
def build_run_context(session, pid, run_state):
    # 延迟导入，避免上下文模块与服务层在导入阶段互相依赖。
    from backend.service import planning, shooting
    plan = planning.read(session, pid)
    data = shooting.read(session, pid)
    tasks = [{'id': row['id'], 'title': row['title'], 'phase': row['phase'], 'status': row['status'],
              'planned_start': row['planned_start'], 'planned_end': row['planned_end'],
              'dependencies': row['details'].get('dependencies', []),
              'scene_refs': row['details'].get('scene_refs', []),
              'estimate_days': row['details'].get('estimate_days')}
             for row in data['tasks'][:200]]
    items = [{'id': row['id'], **{key: row['data'].get(key) for key in
              ('title', 'kind', 'status', 'start_at', 'end_at', 'scene_id', 'location')}}
             for row in data['items'][:200]]
    version = run_state.get('script_version')
    source = plan['source'] if version is None else planning.source_data(session, pid, version=version)
    scenes = [{'id': row['id'], 'scene_number': row['scene_number'], 'location': row['location'],
               'script_version': row['script_version']}
              for row in data['scenes'] if source and row['script_id'] == source['script_id']][:200]
    people = [{'id': row['id'], 'name': row['name'], 'department': row.get('department', '')}
              for row in data['people']]
    resources = [{'id': row['id'], 'title': row['data'].get('title'),
                  'preparation': (row['data'].get('preparation') or {}).get('status', 'pending')}
                 for row in data['resources']]
    return {'scope': run_state.get('scope'), 'message': run_state.get('message', ''),
            'settings': plan['settings'], 'source': source, 'supplements': run_state.get('supplements') or [],
            'constraints': run_state.get('constraints') or [],
            'assumptions': run_state.get('assumptions') or [],
            'impact': run_state.get('impact'),
            'tasks': tasks, 'items': items, 'scenes': scenes,
            'people': people, 'resources': resources}


_REVIEW_FIELDS = ('title', 'status', 'phase', 'category', 'kind', 'planned_start', 'planned_end',
                  'start_at', 'end_at', 'scene_id', 'person_ids', 'resource_ids', 'location',
                  'shots', 'description', 'completion_criteria', 'notes', 'reshoot_log_id')
_REVIEW_DETAILS = ('department', 'assignees', 'person_ids', 'usage_period', 'dependencies',
                   'constraints', 'scene_refs', 'resource_refs', 'estimate_days', 'requires_people')


def _review_value(value, fields):
    """只取复核需要的字段，长说明使用有标记的摘录。"""
    if not isinstance(value, dict):
        return {}
    return {key: (item[:400] + '…' if isinstance(item, str) and len(item) > 400 else item)
            for key, item in value.items() if key in fields}


def _review_ids(values, key=None):
    # 待审草稿可以带有程序检查已报告的非法字段，提取关联时忽略非引用值。
    if not isinstance(values, list):
        return set()
    if key:
        values = (row.get(key) for row in values if isinstance(row, dict))
    return {value for value in values if isinstance(value, str) and value}


# 深度复核使用草稿中的变更和程序检查结果，只补关联事实，不再次构建整份项目快照。
def build_review_context(session, pid, run_state, draft):
    from backend.service import shooting

    data = shooting.facts(session, pid)
    tasks = {row['id']: row for row in data['tasks']}
    items = {row['id']: row['data'] for row in data['items']}
    scene_ids, people_ids, resource_ids, task_ids, item_ids = set(), set(), set(), set(), set()

    def collect(value):
        details = _review_value(value.get('details'), _REVIEW_DETAILS)
        scene_ids.update(_review_ids([value.get('scene_id')]) | _review_ids(details.get('scene_refs'), 'scene_id'))
        people_ids.update(_review_ids(value.get('person_ids')) | _review_ids(details.get('person_ids')))
        resource_ids.update(_review_ids(value.get('resource_ids')) | _review_ids(details.get('resource_refs'), 'record_id'))
        task_ids.update(_review_ids(details.get('dependencies'), 'task_id'))

    operations = []
    changed_targets = set()
    for op in draft['operations']:
        patch = op['patch']
        target = op.get('target_id')
        if target:
            changed_targets.add(target)
        if op['entity'] == 'project_task':
            task_ids.update(key for key in (target, op.get('temp_id')) if key)
            current = tasks.get(target) or {}
            identity = ('title', 'status', 'phase', 'planned_start', 'planned_end')
        else:
            item_ids.update(key for key in (target, op.get('temp_id')) if key)
            current = items.get(target) or {}
            identity = ('title', 'status', 'kind', 'scene_id', 'start_at', 'end_at', 'location')
        collect(current)
        collect(patch)

        change = _review_value(op, ('op_id', 'entity', 'action', 'target_id', 'temp_id', 'reason'))
        patch_details = _review_value(patch.get('details'), _REVIEW_DETAILS)
        if patch:
            change['patch'] = _review_value(patch, _REVIEW_FIELDS)
            if 'details' in patch:
                change['patch']['details'] = patch_details
        if current:
            change['before'] = _review_value(current, set(identity) | (set(patch) & set(_REVIEW_FIELDS)))
            # 原约束一直有效；其他详情只在被修改时提供旧值。
            detail_fields = {'constraints', 'dependencies'} | set(patch_details)
            details = _review_value(current.get('details') or {}, detail_fields)
            if any(details.values()):
                change['before']['details'] = details
        operations.append(change)

    impact = run_state.get('impact') or {}
    task_ids.update(impact.get('task_ids') or [])
    item_ids.update(impact.get('item_ids') or [])
    scene_ids.update(impact.get('scene_ids') or [])
    related_tasks = [row for key, row in tasks.items() if key in task_ids - changed_targets][:25]
    related_items = [{'id': key, **_review_value(row, ('title', 'scene_id', 'start_at', 'end_at', 'location'))}
                     for key, row in items.items() if key in item_ids - changed_targets][:25]
    for row in related_tasks:
        collect(row)
    scene_ids.update(row['scene_id'] for row in related_items if row.get('scene_id'))

    validation = draft['validation']
    issues = [issue for issue in validation.get('issues', [])
              if issue.get('task_id') in task_ids or issue.get('item_id') in item_ids or issue.get('scene_id') in scene_ids
              or not any(issue.get(key) for key in ('task_id', 'item_id', 'scene_id'))]
    uncovered = validation.get('uncovered') or []
    source = draft.get('source') or run_state.get('source') or {}
    return {'message': run_state.get('message', ''), 'supplements': run_state.get('supplements') or [],
            'scope': run_state.get('scope'), 'source': source,
            'constraints': run_state.get('constraints') or [],
            'settings': _review_value(run_state.get('settings') or {}, ('shoot_start', 'shoot_end', 'close_date', 'context')),
            'candidate': {'operations': operations, **_review_value(draft['rationale'], ('summary', 'questions', 'assumptions'))},
            'validation': {'issues': [_review_value(issue, ('code', 'level', 'message', 'task_id', 'item_id', 'scene_id'))
                                      for issue in issues[:25]],
                           'relevant_issue_count': len(issues), 'uncovered_count': len(uncovered),
                           'uncovered': [_review_value(row, ('scene_id', 'scene_number', 'location')) for row in uncovered[:25]]},
            'scenes': [_review_value(row, ('id', 'scene_number', 'location', 'script_version')) for row in data['scenes']
                       if row['id'] in scene_ids and (not source or row['script_id'] == source.get('script_id'))],
            'tasks': [_review_value(row, ('id', 'title', 'status', 'planned_start', 'planned_end')) for row in related_tasks],
            'items': related_items,
            'people': [_review_value(row, ('id', 'name', 'department')) for row in data['people'] if row['id'] in people_ids],
            'resources': [{'id': row['id'], 'title': row['data'].get('title'),
                           'preparation': (row['data'].get('preparation') or {}).get('status')}
                          for row in data['resources'] if row['id'] in resource_ids]}
