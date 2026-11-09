"""识别明确的剧本版本指令，并将模型增量合入原候选。"""
import re
from pydantic import ValidationError
from backend.agent.schemas import Candidate
from backend.common.errors import BusinessError


# 只识别明确的使用指令；「V1 不参与」不能被当成选择 V1。
_VERSION = re.compile(r'(?:^|[，,。；;\n])\s*(?:本次|这次)?\s*(?:请)?\s*'
                      r'(?:只排|仅排|只用|仅用|改用|只以|仅以|使用|用|以|按照|按)\s*'
                      r'[vV]\s*([0-9]{1,9})(?![0-9])')
_BARE_VERSION = re.compile(r'[vV]\s*([0-9]{1,9})[。！!\s]*')
_VERSION_ONLY = re.compile(
    r'\s*(?:本次|这次)?\s*(?:请)?\s*(?:只排|仅排|只用|仅用|改用|只以|仅以|使用|用|以|按照|按)?\s*'
    r'[vV]\s*[0-9]{1,9}(?:\s*的\s*[0-9]+\s*场)?(?:为准)?(?:\s*排期)?'
    r'(?:[，,；;]\s*[vV]\s*[0-9]{1,9}\s*不参与排期)?[。！!\s]*')
_LATEST = re.compile(r'\s*(?:本次|这次)?\s*(?:请)?\s*(?:改用|只用|使用|用|按)?\s*'
                     r'最新(?:的)?已确认(?:的)?(?:剧本)?(?:版本|版)?[。！!\s]*')


def requested_version(message):
    match = _VERSION.search(message) or _BARE_VERSION.fullmatch(message.strip())
    return int(match[1]) if match else None


def is_version_only(message):
    return bool(_VERSION_ONLY.fullmatch(message)) or uses_latest_version(message)


def uses_latest_version(message):
    return bool(_LATEST.fullmatch(message))


def keep_version_operations(operations, data, source):
    """保留选中版本及无版本关联的操作；其他版本的正式记录仍可查阅。"""
    if not source:
        return operations
    other = {row['id'] for row in data['scenes'] if row['script_id'] != source['script_id']}
    if not other:
        return operations
    items = {row['id']: row['data'] for row in data['items']}
    tasks = {row['id']: row for row in data['tasks']}
    kept = []
    for op in operations:
        patch = op['patch']
        if op['entity'] == 'shooting_item':
            old = items.get(op.get('target_id'), {})
            refs = (old.get('scene_id'), patch.get('scene_id'))
        else:
            old = tasks.get(op.get('target_id'), {})
            details = patch.get('details')
            if not isinstance(details, dict):
                details = {}
            refs = []
            for container in (old.get('details', {}), details):
                scene_refs = container.get('scene_refs')
                if isinstance(scene_refs, list):
                    refs.extend(ref.get('scene_id') for ref in scene_refs if isinstance(ref, dict))
        if not any(isinstance(ref, str) and ref in other for ref in refs):
            kept.append(op)
    return kept


def merge_delta(candidate, delta):
    """按操作编号替换或删除，完整保留未被指定的操作。"""
    existing = {op['op_id']: op for op in candidate['operations']}
    changes = {op['op_id']: {**op, 'before': None} for op in delta['operations']}
    removed = set(delta.get('remove_operation_ids') or [])
    if removed - existing.keys() or removed & changes.keys():
        raise BusinessError(422, '增量调整引用了无效的草稿操作，请补充具体要修改的安排')
    for key in changes.keys() & existing.keys():
        if any(changes[key].get(field) != existing[key].get(field)
               for field in ('entity', 'action', 'target_id', 'temp_id')):
            raise BusinessError(422, '增量调整变更了原操作的对象，请明确要调整的安排')
    operations = [changes.get(key, op) for key, op in existing.items() if key not in removed]
    operations.extend(op for key, op in changes.items() if key not in existing)
    try:
        return Candidate.model_validate({**candidate, 'origin': 'model', 'operations': operations,
                                         'questions': delta.get('questions', []),
                                         'summary': delta.get('summary') or candidate.get('summary', ''),
                                         'assumptions': list(dict.fromkeys(
                                             (candidate.get('assumptions') or []) + (delta.get('assumptions') or [])))[:50]}
                                        ).model_dump(mode='json')
    except ValidationError as exc:
        raise BusinessError(422, '增量调整后的草稿有重复编号或超出范围，请缩小调整范围') from exc
