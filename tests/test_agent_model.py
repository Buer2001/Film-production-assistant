# 测试职责：用模拟模型验证 V5 的要求理解、候选生成、模型复核与有限修正，不调用真实模型。
import json
from backend.ai.client import ModelClient
from test_agent_v5 import SCOPE, candidate, client, setup  # noqa: F401  复用夹具与构造
from backend.models.script import Script, SceneBreakdown


# 按调用序号和工具名返回预设结构化结果；记录实际调用顺序，便于断言。
def fake_model(monkeypatch, responder):
    calls = []

    async def chat(self, messages, tools):
        name = tools[0]['function']['name']
        payload = responder(len(calls), name)
        calls.append(name)
        return {'role': 'assistant', 'content': '',
                'tool_calls': [{'id': f'call-{len(calls)}',
                                'function': {'name': name, 'arguments': json.dumps(payload, ensure_ascii=False)}}]}

    monkeypatch.setattr(ModelClient, 'chat', chat)
    return calls


# 模型理解结果：把制片的一句话解析成范围和空问题单。
UNDERSTANDING = {'mode': 'compose', 'scope': SCOPE, 'constraints': [], 'assumptions': ['按开拍期推断'],
                 'questions': [], 'reason': ''}
# 复核通过，不再要求修正。
APPROVED = {'verdict': 'ok', 'findings': [], 'summary': ''}


def add_confirmed_version(client, pid):
    with client.app.state.sessions() as session:
        script = Script(project_id=pid, version_number=2, title='新版', content='新版正文',
                        status='confirmed', confirmed_at='2026-11-05')
        session.add(script)
        session.flush()
        scene = SceneBreakdown(script_id=script.id, sort_order=1, scene_number='1', location='走廊')
        session.add(scene)
        session.flush()
        latest = scene.id
        session.commit()
        return latest


# 模拟升级前已生成候选但尚在等待补充的运行。
def waiting_candidate(client, pid, proposal):
    from backend.agent.state import new_state
    from backend.dao import agent as dao
    message = '保留无关安排，编排开拍第一周'
    with client.app.state.sessions() as session:
        work = dao.add_run(session, pid, mode='compose', request_text=message,
                           state=new_state(message=message, scope=SCOPE, candidate=proposal))
        work.status, work.current_step = 'waiting_input', 'clarify'
        session.commit()
        return work.id


# 自然语言发起：程序检查后直接进入审阅。
def test_natural_language_run_creates_model_draft(client, monkeypatch):
    pid, root, scenes = setup(client)
    calls = fake_model(monkeypatch, lambda index, name: {
        'submit_understanding': UNDERSTANDING,
        'submit_candidate': candidate(scenes),
        'submit_review': APPROVED}[name])

    response = client.post(root + '/runs', json={'message': '帮我排开拍第一周'})
    assert response.status_code == 200, response.text
    run = response.json()
    assert run['status'] == 'waiting_review'
    assert run['scope']['phase'] == SCOPE['phase']
    assert run['scope']['start_date'] == SCOPE['start_date']
    assert calls == ['submit_understanding', 'submit_candidate']
    assert run['draft']['validation']['origin'] == 'model'
    assert run['draft']['validation']['counts'] == {'task': 1, 'shooting': 1}


def test_deep_review_is_optional_and_preserves_draft(client, monkeypatch):
    _, root, scenes = setup(client)
    finding = {'verdict': 'fixable', 'summary': '缺少收尾任务',
               'findings': [{'kind': 'omission', 'message': '缺少收尾任务', 'operation_ids': [],
                             'needs_user': False}]}
    calls = fake_model(monkeypatch, lambda _, name: candidate(scenes) if name == 'submit_candidate' else finding)
    run = client.post(root + '/runs', json={'message': '排开拍第一周', 'scope': SCOPE}).json()
    assert run['status'] == 'waiting_review'
    assert calls == ['submit_candidate']
    endpoint = root + f'/runs/{run["id"]}'
    result = client.post(endpoint + '/deep-review', json={'revision': run['draft']['revision']})
    assert result.status_code == 200, result.text
    assert result.json()['findings'][0]['message'] == '缺少收尾任务'
    assert calls == ['submit_candidate', 'submit_review']
    assert client.get(endpoint).json()['draft'] == run['draft']


def test_deep_review_sends_only_changes_and_relevant_evidence(client, monkeypatch):
    from backend.ai import agent as ai_agent
    pid, root, older = setup(client)
    scene_id = add_confirmed_version(client, pid)
    planning = f'/api/projects/{pid}/planning'
    tasks = {}
    for title in ('确认场地', '无关报销'):
        revision = client.get(planning).json()['revision']
        response = client.post(planning + '/tasks', json={'revision': revision, 'task': {
            'title': title, 'description': '原始说明' * 400, 'planned_end': '2026-11-09',
        }})
        assert response.status_code == 200, response.text
        tasks[title] = next(row['id'] for row in response.json()['tasks'] if row['title'] == title)

    proposal = candidate([scene_id])
    proposal['operations'][0] = {'op_id': 'op-1', 'entity': 'project_task', 'action': 'update',
                                  'target_id': tasks['确认场地'], 'patch': {'planned_end': '2026-11-10'},
                                  'reason': '配合拍摄'}
    run = client.post(root + '/runs', json={'scope': SCOPE, 'message': '拍新版，场地截止改为11月10日',
                                           'candidate': proposal}).json()
    assert run['status'] == 'waiting_review'
    captured = []

    async def reflect(payload, **kwargs):
        captured.append(payload)
        return APPROVED

    monkeypatch.setattr(ai_agent, 'reflect', reflect)
    result = client.post(f'{root}/runs/{run["id"]}/deep-review', json={'revision': run['draft']['revision']})
    assert result.status_code == 200, result.text
    payload, = captured
    assert [row['id'] for row in payload['scenes']] == [scene_id]
    changes = payload['candidate']['operations']
    assert changes[0]['before']['planned_end'] == '2026-11-09'
    assert changes[0]['patch']['planned_end'] == '2026-11-10'
    serialized = json.dumps(payload, ensure_ascii=False)
    assert '原始说明' not in serialized and '无关报销' not in serialized
    assert all(scene not in serialized for scene in older)


# 制片自己提交的候选不做模型复核，不产生任何模型调用。
def test_manual_candidate_skips_model(client, monkeypatch):
    pid, root, scenes = setup(client)

    async def never(*args, **kwargs):
        raise AssertionError('制片提交的候选不应调用模型')

    monkeypatch.setattr(ModelClient, 'chat', never)
    response = client.post(root + '/runs', json={'mode': 'compose', 'message': '按范围编排',
                                                 'scope': SCOPE, 'candidate': candidate(scenes)})
    assert response.status_code == 200, response.text
    assert response.json()['reflect_status'] == 'skipped_manual'


def test_latest_confirmed_version_is_the_only_generation_source(client, monkeypatch):
    from backend.ai import agent as ai_agent
    pid, root, older = setup(client)
    latest = add_confirmed_version(client, pid)

    async def propose(payload, **kwargs):
        assert [row['id'] for row in payload['scenes']] == [latest]
        assert payload['scenes'][0]['script_version'] == 2
        return candidate([latest])

    monkeypatch.setattr(ai_agent, 'propose', propose)
    response = client.post(root + '/runs', json={'message': '编排拍摄', 'scope': SCOPE})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['script_version'] == 2
    assert result['draft']['validation']['uncovered'] == []
    assert result['preview_operations'][1]['patch']['scene_id'] != older[0]


def test_version_supplement_only_replans_missing_scenes(client, monkeypatch):
    from backend.ai import agent as ai_agent
    pid, root, older = setup(client)
    latest = add_confirmed_version(client, pid)
    proposal = candidate(older, origin='model')
    run_id = waiting_candidate(client, pid, proposal)
    endpoint = f'{root}/runs/{run_id}'
    assert len(client.get(endpoint).json()['preview_operations']) == 2
    calls = []

    async def supplement(payload, **kwargs):
        calls.append(payload)
        changed = candidate([latest], origin='model')['operations'][1]
        return {'operations': [changed], 'remove_operation_ids': ['op-1']}

    monkeypatch.setattr(ai_agent, 'supplement', supplement)
    response = client.post(endpoint + '/resume', json={
        'expected_version': 0, 'decision': 'provide_input',
        'message': '本次仅以 V2 的 1 场为准，V1 不参与排期。',
    })
    assert response.status_code == 200, response.text
    run = response.json()
    assert run['status'] == 'waiting_review'
    assert len(calls) == 1 and calls[0]['missing_scene_ids'] == [latest]
    assert calls[0]['message'] == '保留无关安排，编排开拍第一周'
    operations = run['draft']['operations']
    assert operations[0]['patch'] == proposal['operations'][0]['patch']
    assert operations[1]['patch']['scene_id'] == latest


def test_version_supplement_reuses_matching_candidate_without_model(client, monkeypatch):
    pid, root, _ = setup(client)
    latest = add_confirmed_version(client, pid)
    proposal = candidate([latest], origin='model')
    run_id = waiting_candidate(client, pid, proposal)
    calls = fake_model(monkeypatch, lambda *_: {})
    response = client.post(f'{root}/runs/{run_id}/resume', json={
        'expected_version': 0, 'decision': 'provide_input', 'message': '只排 V2',
    })
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'waiting_review'
    assert response.json()['draft']['operations'][1]['patch']['scene_id'] == latest
    assert calls == []


def test_text_supplement_merges_only_returned_operations(client, monkeypatch):
    from backend.ai import agent as ai_agent
    pid, root, scenes = setup(client)
    proposal = candidate(scenes, origin='model')
    run_id = waiting_candidate(client, pid, proposal)

    async def supplement(payload, **kwargs):
        assert payload['latest_supplement'] == '第一场下午拍'
        assert len(payload['existing_operations']) == 2
        updated = proposal['operations'][1]
        return {'operations': [{**updated, 'patch': {**updated['patch'],
                'start_at': '2026-11-10T14:00', 'end_at': '2026-11-10T16:00'}}]}

    monkeypatch.setattr(ai_agent, 'supplement', supplement)
    response = client.post(f'{root}/runs/{run_id}/resume', json={
        'expected_version': 0, 'decision': 'provide_input', 'message': '第一场下午拍',
    })
    assert response.status_code == 200, response.text
    operations = response.json()['draft']['operations']
    assert operations[0]['patch'] == proposal['operations'][0]['patch']
    assert operations[1]['patch']['start_at'] == '2026-11-10T14:00'


def test_background_returns_run_id_then_publishes_saved_progress(client, monkeypatch):
    from backend.ai import agent as ai_agent
    _, root, scenes = setup(client)
    async def propose(payload, **kwargs):
        return candidate(scenes)
    monkeypatch.setattr(ai_agent, 'propose', propose)
    response = client.post(root + '/runs', json={'message': '编排拍摄', 'scope': SCOPE, 'background': True})
    assert response.status_code == 200, response.text
    initial = response.json()
    assert (initial['status'], initial['current_step']) == ('running', 'understand')
    result = client.get(root + '/runs/' + initial['id']).json()
    assert result['status'] == 'waiting_review'
    assert len(result['preview_operations']) == 2


def test_background_model_failure_stops_polling_with_error(client, monkeypatch):
    _, root, _ = setup(client)

    async def broken(*args, **kwargs):
        raise RuntimeError('模型未配置')

    monkeypatch.setattr(ModelClient, 'chat', broken)
    response = client.post(root + '/runs', json={'message': '编排拍摄', 'scope': SCOPE, 'background': True})
    assert response.status_code == 200, response.text
    result = client.get(root + '/runs/' + response.json()['id']).json()
    assert result['status'] == 'failed'
    assert '模型配置' in result['error']
    assert result['draft'] is None


# 模型通信失败转成业务错误，不把半成品当成功。
def test_model_failure_returns_business_error(client, monkeypatch):
    pid, root, scenes = setup(client)

    async def broken(*args, **kwargs):
        raise RuntimeError('模型未配置')

    monkeypatch.setattr(ModelClient, 'chat', broken)
    response = client.post(root + '/runs', json={'message': '排开拍第一周'})
    assert response.status_code == 502
