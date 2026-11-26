"""Real owner/API acceptance for the single SQLite + rollout format."""
import asyncio
import json
import sqlite3
import weakref
from pathlib import Path
import pytest
from XBotv2.tests.runtime import thread_scope
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.messages import CompactionSummaryMessage
from XBotv2.agentloop.api.contracts import AGENT_LOOP,InboxItem,HumanInput
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.persistence.api.contracts import PERSISTENCE
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.persistence.api.models import CommitUncertain,StreamCorrupt
from XBotv2.session.api.contracts import SESSIONS,OpenSession

async def idle(loop):
    async with asyncio.timeout(5):
        while loop.busy:
            await asyncio.sleep(.005)

def rows(path,query):
    with sqlite3.connect(path) as connection:
        return connection.execute(query).fetchall()

@pytest.fixture
async def opened(tmp_path):
    paths=RuntimePaths.from_data_dir(tmp_path/'data')
    model=MockLLM([{'content':'reply'} for _ in range(8)])
    scope=await thread_scope(paths=paths,session_id='session',llm_override=model,extra_plugins=[{'id':'caption','config':{'auto':False}}])
    try:
        yield paths,scope,model
    finally:
        await scope.root.close()

async def test_empty_rename_and_single_body_idempotency(opened):
    paths,scope,model=opened
    manager=scope.root.require(SESSIONS); loop=scope.require(AGENT_LOOP)
    assert not paths.session('session').root.exists()
    await manager.rename_session('session','仅标题')
    db=paths.session('session').database_file
    assert rows(db,'SELECT title FROM session')==[('仅标题',)]
    assert not paths.session('session').thread('main').rollout_file.exists()
    await loop.send_message('中文唯一正文','original')
    await idle(loop)
    text=paths.session('session').thread('main').rollout_file.read_text()
    assert text.count('中文唯一正文')==1
    assert rows(db,'SELECT COUNT(*) FROM inbox')==[(0,)]
    assert rows(db,'SELECT COUNT(*) FROM input_ids')==[(1,)]
    await loop.send_message('中文唯一正文','original')
    await idle(loop)
    assert model.call_count==1
    assert paths.session('session').thread('main').rollout_file.read_text()==text
    with pytest.raises(OperationError,match='different content'):
        await loop.send_message('different','original')
    assert not tuple(paths.session('session').root.rglob('*.json'))
    await manager.close_session('session')
    reopened=await manager.open(OpenSession('session','main',None,None,'resume',False,model_override=model))
    assert reopened.require(LOOP_STATE).metadata.value.title=='仅标题'
    assert [m.id for m in reopened.require(LOOP_STATE).history][:1]==['original']

@pytest.mark.parametrize("retry_first",[True,False])
async def test_sql_failure_replays_before_next_accept_and_retry(opened,monkeypatch,retry_first):
    paths,scope,model=opened
    import XBotv2.agentloop.impl.storage_projection as stream
    original=stream.project
    failed=False
    def fail_after_log(c,thread,batch):
        nonlocal failed
        record,offset,length=batch[0]
        path=paths.session('session').thread('main').rollout_file
        if not failed and record['kind']=='input_accepted' and path.exists() and path.stat().st_size>offset:
            failed=True
            raise sqlite3.OperationalError('controlled projection failure')
        return original(c,thread,batch)
    monkeypatch.setattr(stream,'project',fail_after_log)
    loop=scope.require(AGENT_LOOP)
    with pytest.raises(CommitUncertain):
        await loop.send_message('accepted before SQL failure','uncertain')
    db=paths.session('session').database_file
    assert rows(db,'SELECT indexed_seq FROM stream_heads')==[(0,)]
    if retry_first:
        await loop.send_message('accepted before SQL failure','uncertain')
        await idle(loop)
        assert model.call_count==1
    assert rows(db,'SELECT indexed_seq FROM stream_heads')[0][0]>=0
    await loop.send_message('next','next')
    await idle(loop)
    assert paths.session('session').thread('main').rollout_file.read_text().count('accepted before SQL failure')==1
    assert rows(db,'SELECT input_id FROM input_ids ORDER BY input_id')==[('next',),('uncertain',)]
    async with asyncio.timeout(5):
        while scope.require(AGENT_LOOP).pending_input_count or scope.require(AGENT_LOOP).busy:
            await asyncio.sleep(.005)
    inputs=[message.id for message in scope.require(LOOP_STATE).history if message.kind=='human_input']
    assert inputs==['uncertain','next']
    assert model.call_count==2
    assert rows(db,'SELECT COUNT(*) FROM inbox')==[(0,)]

async def test_compaction_releases_archived_bodies_and_pages_canonical(opened):
    paths,scope,model=opened
    history=scope.require(LOOP_STATE).history
    from XBotv2.core.api.messages import HumanInputMessage
    from XBotv2.core.api.parts import TextPart
    original=HumanInputMessage(id='old',parts=(TextPart(text='large original'*1000),))
    reference=weakref.ref(original)
    await history.append(original)
    del original
    await history.replace_range(0,1,[CompactionSummaryMessage(id='summary',summary='small')],operation='compact',preserve_transcript=True)
    import gc
    gc.collect()
    assert reference() is None
    assert len(history)==1
    persistence=scope.root.require(ARCHIVE)
    page=await persistence.message_page('session','main',limit=1)
    assert page.items[0].id=='old'
    assert not hasattr(history,'_transcript') and not hasattr(history,'_seen_ids')
    await history.clear()
    assert not (await persistence.message_page('session','main',limit=1)).items

async def test_tail_repair_and_complete_corruption_rejection(opened):
    paths,scope,model=opened
    loop=scope.require(AGENT_LOOP)
    await loop.send_message('kept','kept');await idle(loop)
    manager=scope.root.require(SESSIONS)
    await manager.close_session('session')
    rollout=paths.session('session').thread('main').rollout_file
    size=rollout.stat().st_size
    with rollout.open('ab') as output:
        output.write(b'{"unfinished":')
    resumed=await manager.open(OpenSession('session','main',None,None,'resume',False,model_override=model))
    assert rollout.stat().st_size==size
    await manager.close_session('session')
    with rollout.open('ab') as output:
        output.write(b'{complete bad json}\n')
    with pytest.raises(Exception,match='Invalid rollout'):
        await manager.open(OpenSession('session','main',None,None,'resume',False,model_override=model))
    assert rollout.stat().st_size>size

async def test_fork_all_threads_retires_pending_even_after_rebuild(opened):
    paths,scope,model=opened
    manager=scope.root.require(SESSIONS)
    loop=scope.require(AGENT_LOOP)
    await loop.send_message('committed source','source');await idle(loop)
    await loop.submit_input(InboxItem(id='pending-source',target=InboxTarget.NEXT_TURN,input=HumanInput(content='pending does not execute in fork')),wake=False)
    from XBotv2.session.api.contracts import OpenThread
    child=await manager.open_thread(OpenThread('session','child-1','main',None,None,'new',False,selected_agent='default',model_override=model))
    await child.require(AGENT_LOOP).submit_input(InboxItem(id='child-pending',target=InboxTarget.NEXT_TURN,input=HumanInput(content='child pending')),wake=False)
    target=await manager.fork_session('session')
    persistence=scope.root.require(ARCHIVE)
    assert [value.thread_id for value in (await manager.list_threads(target)).items]==['child-1','main']
    assert rows(paths.session(target).database_file,'SELECT COUNT(*) FROM inbox')==[(0,)]
    assert rows(paths.session('session').database_file,'SELECT COUNT(*) FROM inbox')==[(2,)]
    assert paths.session(target).thread('main').rollout_file.stat().st_ino!=paths.session('session').thread('main').rollout_file.stat().st_ino
    assert paths.session(target).database_file.stat().st_ino!=paths.session('session').database_file.stat().st_ino
    # Destroy only rebuildable projections, preserving SQL authority.
    def reset(c):
        for table in ('records','message_refs','surface','transcript','lineage','inbox','input_ids','input_facts','open_transactions','turn_starts'):
            c.execute('DELETE FROM '+table)
        c.execute('UPDATE stream_heads SET indexed_seq=0,indexed_offset=0,indexed_mtime_ns=0')
        c.execute('DELETE FROM history_state')
    await scope.root.require(PERSISTENCE).worker.call(paths.session(target).database_file,reset)
    store=persistence._store(target,'main')
    assert not await store.inbox.load()
    page=await persistence.message_page(target,'main',limit=5)
    assert page.items[0].id=='source'
    assert rows(paths.session(target).database_file,"SELECT retired FROM input_ids WHERE input_id='pending-source'")==[(1,)]
    before=model.call_count
    forked=await manager.open(OpenSession(target,'main',None,None,'resume',False,model_override=model))
    await asyncio.sleep(.02)
    assert not forked.require(AGENT_LOOP).busy and model.call_count==before
    assert forked.require(LOOP_STATE).history[0].id=='source'


async def test_fork_many_pending_inputs_rebuilds_retirement_and_usage(opened):
    from XBotv2.usage.api.service import USAGE_COUNTERS_KEY, USAGE_STATE_NAMESPACE
    paths, scope, _ = opened
    manager = scope.root.require(SESSIONS)
    loop = scope.require(AGENT_LOOP)
    for index in range(505):
        await loop.submit_input(InboxItem(
            id=f'pending-{index:04}', target=InboxTarget.NEXT_TURN,
            input=HumanInput(content=f'content {index}'),
        ), wake=False)
    backend = scope.root.require(PERSISTENCE)
    usage = backend.state('session', 'main').namespace(USAGE_STATE_NAMESPACE)
    counters = {'input': 123, 'output': 7}
    await usage.set(USAGE_COUNTERS_KEY, {'total_counters': counters})
    target = await manager.fork_session('session')
    target_db = paths.session(target).database_file
    source_db = paths.session('session').database_file
    assert rows(source_db, 'SELECT COUNT(*) FROM inbox') == [(505,)]
    assert rows(target_db, 'SELECT COUNT(*) FROM inbox') == [(0,)]
    assert rows(target_db, 'SELECT COUNT(*) FROM input_ids WHERE retired=1') == [(505,)]
    boundary = json.loads(paths.session(target).thread('main').rollout_file.read_text().splitlines()[-1])
    assert boundary['kind'] == 'fork_boundary'
    assert boundary['data']['discard_pending'] is True
    assert 'input_ids' not in boundary['data']
    assert boundary['data']['origins']['usage'] == counters
    target_usage = await backend.state(target, 'main').namespace(USAGE_STATE_NAMESPACE).get(USAGE_COUNTERS_KEY)
    assert target_usage['total_counters']['input'] == 0

    def reset(c):
        for table in ('records', 'inbox', 'input_ids', 'input_facts', 'history_state'):
            c.execute('DELETE FROM ' + table)
        c.execute('UPDATE stream_heads SET indexed_seq=0,indexed_offset=0,indexed_mtime_ns=0')
    await backend.worker.call(target_db, reset)
    store = scope.root.require(ARCHIVE)._store(target, 'main')
    assert not await store.inbox.load()
    assert rows(target_db, 'SELECT COUNT(*) FROM input_ids WHERE retired=1') == [(505,)]
    assert rows(target_db, "SELECT COUNT(*) FROM input_facts WHERE status='discarded'") == [(505,)]


async def test_fork_pages_more_than_500_threads_and_cuts(opened):
    paths, scope, _ = opened
    loop = scope.require(AGENT_LOOP)
    await loop.submit_input(InboxItem(id='seed', target=InboxTarget.NEXT_TURN,
                                     input=HumanInput(content='seed')), wake=False)
    backend = scope.root.require(PERSISTENCE)
    source_db = paths.session('session').database_file

    def seed(c):
        selection, created = c.execute(
            "SELECT selection,created_at FROM threads WHERE thread_id='main'"
        ).fetchone()
        c.executemany('INSERT INTO threads VALUES(?,?,?,?,?)', (
            (f'child-{i:04}', 'main', 'default', selection, created) for i in range(505)
        ))
        c.executemany('INSERT INTO stream_heads(stream_id) VALUES(?)', (
            (f'child-{i:04}',) for i in range(505)
        ))
        c.commit()
    await backend.worker.call(source_db, seed)
    target = await scope.root.require(SESSIONS).fork_session('session')
    target_db = paths.session(target).database_file
    assert rows(target_db, 'SELECT COUNT(*) FROM threads') == [(506,)]
    assert rows(target_db, 'SELECT COUNT(*) FROM stream_heads') == [(506,)]
    last = json.loads(paths.session(target).thread('child-0504').rollout_file.read_text())
    assert last['kind'] == 'fork_boundary'
    assert last['data']['source_seq'] == last['data']['source_offset'] == 0
    assert rows(source_db, 'SELECT COUNT(*) FROM inbox') == [(1,)]


async def test_fork_thread_owner_failure_does_not_publish(opened):
    from XBotv2.session.api.storage import FORK_COPY_THREAD
    paths, scope, _ = opened
    loop = scope.require(AGENT_LOOP)
    await loop.submit_input(InboxItem(id='pending', target=InboxTarget.NEXT_TURN,
                                     input=HumanInput(content='source')), wake=False)
    def fail(_event):
        raise RuntimeError('thread owner failed')
    release = scope.root.on(FORK_COPY_THREAD, fail)
    try:
        with pytest.raises(RuntimeError, match='thread owner failed'):
            await scope.root.require(SESSIONS).fork_session('session')
    finally:
        release()
    assert [path.name for path in paths.sessions_dir.iterdir()] == ['session']
    assert rows(paths.session('session').database_file, 'SELECT COUNT(*) FROM inbox') == [(1,)]
    assert not any((paths.data_dir / '.preparing').iterdir())


async def test_fork_usage_origin_comes_from_frozen_copy(opened):
    from XBotv2.session.api.storage import FORK_COPY_STATE
    from XBotv2.usage.api.service import USAGE_COUNTERS_KEY, USAGE_STATE_NAMESPACE
    paths, scope, _ = opened
    loop = scope.require(AGENT_LOOP)
    await loop.submit_input(InboxItem(id='pending', target=InboxTarget.NEXT_TURN,
                                     input=HumanInput(content='source')), wake=False)
    backend = scope.root.require(PERSISTENCE)
    usage = backend.state('session', 'main').namespace(USAGE_STATE_NAMESPACE)
    await usage.set(USAGE_COUNTERS_KEY, {'total_counters': {'input': 42}})

    async def mutate_source(_event):
        await usage.set(USAGE_COUNTERS_KEY, {'total_counters': {'input': 99}})

    release = scope.root.on(FORK_COPY_STATE, mutate_source)
    try:
        target = await scope.root.require(SESSIONS).fork_session('session')
    finally:
        release()
    boundary = json.loads(paths.session(target).thread('main').rollout_file.read_text().splitlines()[-1])
    assert boundary['data']['origins']['usage']['input'] == 42
    assert (await usage.get(USAGE_COUNTERS_KEY))['total_counters']['input'] == 99


@pytest.mark.parametrize('fail', [False, True])
async def test_fork_staging_record_cache_released_on_publish_or_failure(opened, fail):
    from XBotv2.session.api.storage import FORK_COPY_THREAD
    paths, scope, _ = opened
    loop = scope.require(AGENT_LOOP)
    await loop.submit_input(InboxItem(id='pending', target=InboxTarget.NEXT_TURN,
                                     input=HumanInput(content='cached')), wake=False)
    backend = scope.root.require(PERSISTENCE)
    staging_roots = []

    async def read_staged(event):
        root = backend.paths(event.target_session_id).root
        staging_roots.append(root)
        store = scope.root.require(ARCHIVE)._store(event.target_session_id, event.thread_id)
        assert len(await store.inbox.load()) == 1
        assert any(Path(key[1]).is_relative_to(root) for key in backend.record_cache._entries)
        if fail:
            raise RuntimeError('after staged read')

    release = scope.root.on(FORK_COPY_THREAD, read_staged)
    try:
        if fail:
            with pytest.raises(RuntimeError, match='after staged read'):
                await scope.root.require(SESSIONS).fork_session('session')
        else:
            await scope.root.require(SESSIONS).fork_session('session')
    finally:
        release()
    assert len(staging_roots) == 1
    assert not any(Path(key[1]).is_relative_to(staging_roots[0]) for key in backend.record_cache._entries)

async def test_task_rows_and_process_workspace_preferences_use_owned_tables(opened):
    paths,scope,model=opened
    from XBotv2.todolist.api.service import GET_TODOS
    from XBotv2.core.api.operations import EmptyRequest
    # The ordinary service/tool path writes structured task rows.
    service=scope.require('todolist')
    outcome=await service.task_create('真实任务','独立表正文')
    assert outcome.kind=='succeeded'
    assert (await service.snapshot()).tasks[0].subject=='真实任务'
    db=paths.session('session').database_file
    assert rows(db,'SELECT subject,description FROM todolist_tasks')==[('真实任务','独立表正文')]
    assert rows(db,"SELECT COUNT(*) FROM plugin_kv WHERE key='snapshot'")==[(0,)]
    from XBotv2.workspaces.api.contracts import WORKSPACES
    registry=scope.root.require(WORKSPACES)
    import inspect
    workspace=await registry.create(str(paths.data_dir.parent/'workspace'))
    assert (paths.data_dir/'plugin-state.sqlite3').exists()
    assert not (paths.data_dir/'state.json').exists()

async def test_stale_metadata_cannot_undo_explicit_session_rename(opened):
    paths,scope,model=opened
    state=scope.require(LOOP_STATE)
    stale=state.metadata.value
    await scope.root.require(SESSIONS).rename_session('session','new authoritative title')
    from XBotv2.core.api.metadata import THREAD_METADATA_CHANGED,ThreadMetadataChanged
    await scope.emit(THREAD_METADATA_CHANGED,ThreadMetadataChanged('session','main',stale,stale.model_copy(update={'provider_override':'old-choice'})))
    assert rows(paths.session('session').database_file,'SELECT title FROM session')==[('new authoritative title',)]
    assert (await scope.root.require(SESSIONS).session_summary('session')).title=='new authoritative title'

async def test_multiple_inputs_start_one_turn_and_restore_one_turn(opened):
    paths,scope,model=opened
    loop=scope.require(AGENT_LOOP)
    from XBotv2.agentloop.api.contracts import RuntimeInput
    await loop.submit_input(InboxItem(id='steer',target=InboxTarget.NEXT_STEP,input=HumanInput(content='steer first')),wake=False)
    await loop.submit_input(InboxItem(id='notice',target=InboxTarget.NEXT_STEP,input=RuntimeInput(source='test',event='notice',content='notice first')),wake=False)
    await loop.send_message('primary','primary');await idle(loop)
    assert scope.require(LOOP_STATE).turn_count==1
    db=paths.session('session').database_file
    assert rows(db,"SELECT COUNT(*) FROM records WHERE kind='input_committed'")==[(3,)]
    assert rows(db,'SELECT turn_count FROM history_state')==[(1,)]
    manager=scope.root.require(SESSIONS)
    await manager.close_session('session')
    resumed=await manager.open(OpenSession('session','main',None,None,'resume',False,model_override=model))
    assert resumed.require(LOOP_STATE).turn_count==1

async def test_install_workset_keeps_turn_markers_across_durable_batches(opened, tmp_path, monkeypatch):
    paths, scope, _ = opened
    from XBotv2.persistence.impl import stream

    appends = []
    original = stream.append_file

    def append_file(path, payload, offset, durable_parent):
        appends.append(payload.count(b"\n"))
        return original(path, payload, offset, durable_parent)

    monkeypatch.setattr(stream, "append_file", append_file)
    messages = [
        {"kind": "human_input", "id": f"message-{index}", "parts": [],
         "steering": index == 3}
        for index in range(150)
    ]
    document = {
        "format": "xbot.session-workset", "version": 1,
        "source_session": "source", "source_thread": "main",
        "title": "Imported", "provider": "mock", "model": "mock", "messages": messages,
    }
    archive = scope.root.require(ARCHIVE)
    await archive.install_workset(document, tmp_path, None, "restored")

    rollout = paths.session("restored").thread("main").rollout_file
    records = [json.loads(line) for line in rollout.read_bytes().splitlines()]
    assert appends == [128, 128, 43]
    assert [record["seq"] for record in records] == list(range(1, 300))
    assert [record["data"]["input_id"] for record in records if record["kind"] == "turn_started"] == [
        message["id"] for message in messages if not message["steering"]
    ]
    assert await archive.turn_count("restored", "main") == 149
    page = await archive.message_page("restored", "main", limit=2)
    assert [message.id for message in page.items] == ["message-148", "message-149"]
    display = await archive.display_page("restored", "main", limit=150)
    assert [record.id for record in display.items] == [message["id"] for message in messages]


async def test_staged_workset_index_failure_leaves_no_published_session(
    opened, tmp_path, monkeypatch
):
    paths, scope, _ = opened
    from XBotv2.agentloop.impl import storage_projection

    project = storage_projection.project
    failure_injected = False

    def fail_later_batch(connection, thread, batch):
        nonlocal failure_injected
        if batch[0][0]["seq"] > 128 and not failure_injected:
            failure_injected = True
            raise sqlite3.OperationalError("controlled staged index failure")
        return project(connection, thread, batch)

    monkeypatch.setattr(storage_projection, "project", fail_later_batch)
    document = {
        "format": "xbot.session-workset",
        "version": 1,
        "source_session": "source",
        "source_thread": "main",
        "title": "Imported",
        "provider": "mock",
        "model": "mock",
        "messages": [
            {"kind": "human_input", "id": f"message-{index}", "parts": []} for index in range(70)
        ],
    }
    archive = scope.root.require(ARCHIVE)
    with pytest.raises(CommitUncertain):
        await archive.install_workset(document, tmp_path, None, "restored")
    assert not paths.session("restored").root.exists()

    await archive.install_workset(document, tmp_path, None, "restored")
    assert await archive.turn_count("restored", "main") == 70
    page = await archive.message_page("restored", "main", limit=1)
    assert [message.id for message in page.items] == ["message-69"]


async def test_canonical_export_import_preserves_surface_and_retires_pending(opened,tmp_path):
    paths,scope,model=opened
    loop=scope.require(AGENT_LOOP)
    await loop.send_message('original archive','source');await idle(loop)
    history=scope.require(LOOP_STATE).history
    await history.replace_range(0,len(history),[CompactionSummaryMessage(id='summary',summary='small surface')],operation='compact',preserve_transcript=True)
    await loop.submit_input(InboxItem(id='not-inherited',target=InboxTarget.NEXT_TURN,input=HumanInput(content='not executed by import')),wake=False)
    persistence=scope.root.require(ARCHIVE)
    output=tmp_path/'export.jsonl'
    await persistence.export_rollout('session','main',output)
    target=await persistence.import_rollout(output)
    store=persistence._store(target,'main')
    assert [message.id for message in await store.history.load_surface()]==['summary']
    assert (await persistence.message_page(target,'main',limit=1)).items[-1].kind=='assistant'
    assert not await store.inbox.load()
    await scope.root.require(SESSIONS).delete_session(target)
    assert not paths.session(target).root.exists()
    bad=tmp_path/'bad.jsonl'
    bad.write_bytes(output.read_bytes()+b'{broken}\n')
    sessions_before={path.name for path in paths.sessions_dir.iterdir()}
    with pytest.raises(ValueError,match='Invalid canonical'):
        await persistence.import_rollout(bad)
    assert {path.name for path in paths.sessions_dir.iterdir()}==sessions_before

async def test_tool_result_projection_failure_recovers_live_working_set_without_reexecution(opened,monkeypatch,tmp_path):
    paths,scope,model=opened
    from XBotv2.agentloop.api.contracts import TOOLS
    from XBotv2.core.api.tools import Tool,succeeded_text
    from XBotv2.interactions.api.contracts import CLIENT_EVENTS
    from XBotv2.permissions.api.models import Allowed,PermissionRequest
    writes=[]
    def write_once():
        writes.append('executed')
        (tmp_path/'side-effect').write_text('executed once')
        return succeeded_text('unique actual tool result')
    scope.require(TOOLS).register(Tool.from_function(write_once),owner=scope,cleanup='fiber')
    model.responses[:]=[{'tool_calls':[{'id':'provider-call','name':'write_once','args':{}}]},{'content':'after recovery'}]
    import XBotv2.agentloop.impl.storage_projection as stream
    original=stream.project
    failed=False
    def fail_result(c,thread,batch):
        nonlocal failed
        record,offset,length=batch[0]
        if not failed and record['kind']=='message' and record['data']['message']['kind']=='tool' and paths.session('session').thread('main').rollout_file.stat().st_size>offset:
            failed=True
            raise sqlite3.OperationalError('tool result projection failed')
        return original(c,thread,batch)
    monkeypatch.setattr(stream,'project',fail_result)
    async def approve():
        async with asyncio.timeout(5):
            while True:
                pending=scope.require(CLIENT_EVENTS).pending_interactions()
                for item in pending:
                    if isinstance(item,PermissionRequest):
                        scope.require(CLIENT_EVENTS).resolve(item.interaction_id,Allowed(scope='once'))
                        return
                await asyncio.sleep(.005)
    approval=asyncio.create_task(approve())
    try:
        loop=scope.require(AGENT_LOOP)
        await loop.send_message('execute one real tool','first')
        await approval;await idle(loop)
        assert failed and writes==['executed']
        assert (tmp_path/'side-effect').read_text()=='executed once'
        canonical=await scope.root.require(ARCHIVE).message_page('session','main',limit=10)
        assert [m.id for m in scope.require(LOOP_STATE).history]==[m.id for m in canonical.items]
        await loop.send_message('continue in same owner','second');await idle(loop)
        assert writes==['executed'] and model.call_count==2
        request=model.request_history[-1]
        assert 'unique actual tool result' in request.model_dump_json()
    finally:
        approval.cancel()
        await asyncio.gather(approval,return_exceptions=True)

@pytest.mark.parametrize('operation',['delete','root-close'])
async def test_storage_close_waits_for_actual_archive_file_reader(opened,monkeypatch,operation):
    paths,scope,model=opened
    loop=scope.require(AGENT_LOOP)
    await loop.send_message('archive reader','source');await idle(loop)
    import threading
    import XBotv2.persistence.impl.stream as stream
    started=threading.Event();release=threading.Event()
    scope.root.require(PERSISTENCE).record_cache.clear()
    original=stream.read_record_bytes
    def blocked(*args):
        started.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(stream,'read_record_bytes',blocked)
    persistence=scope.root.require(ARCHIVE)
    reading=asyncio.create_task(persistence.message_page('session','main',limit=1))
    closing=None
    probe=scope.root.require(PERSISTENCE).database('session',owner='agentloop',tables=('history_state',))
    try:
        assert await asyncio.to_thread(started.wait,5)
        closing=asyncio.create_task(scope.root.require(SESSIONS).delete_session('session') if operation=='delete' else scope.root.close())
        async with asyncio.timeout(5):
            while scope.is_active:
                await asyncio.sleep(.005)
        async with asyncio.timeout(5):
            while True:
                probe_task=asyncio.create_task(probe.exists())
                try:await probe_task
                except asyncio.CancelledError:
                    continue
                except RuntimeError as error:
                    assert 'closing' in str(error)
                    break
                await asyncio.sleep(.005)
        assert not closing.done() and not release.is_set()
        if operation=='root-close':
            with pytest.raises(RuntimeError,match='closing'):
                await persistence.message_page('session','main',limit=1)
        assert paths.session('session').database_file.exists()
        release.set()
        await asyncio.wait_for(closing,5)
        with pytest.raises(asyncio.CancelledError):
            await reading
        if operation=='delete':
            assert not paths.session('session').root.exists()
    finally:
        release.set()
        await asyncio.gather(reading,*([closing] if closing is not None else []),return_exceptions=True)

async def test_large_working_set_pages_compacts_and_clears_without_archive_residency(opened):
    paths,scope,model=opened
    from XBotv2.core.api.messages import HumanInputMessage
    from XBotv2.core.api.parts import TextPart
    history=scope.require(LOOP_STATE).history
    await history.extend(HumanInputMessage(id=f'message-{index}',parts=(TextPart(text=f'body-{index}'),)) for index in range(513))
    archive=scope.root.require(ARCHIVE)
    newest=await archive.message_page('session','main',limit=500)
    assert len(newest.items)==500 and newest.older_cursor is not None
    older=await archive.message_page('session','main',limit=500,cursor=newest.older_cursor)
    assert len(older.items)==13 and older.older_cursor is None
    assert len(await archive.surface('session','main'))==513
    await history.replace_range(0,len(history),(CompactionSummaryMessage(id='large-summary',summary='small'),),operation='compact',preserve_transcript=True)
    assert [m.id for m in await archive.surface('session','main')]==['large-summary']
    assert len((await archive.message_page('session','main',limit=500)).items)==500
    await history.clear()
    assert not (await archive.message_page('session','main',limit=500)).items

@pytest.mark.parametrize('mutation',['edit','retarget'])
async def test_uncertain_pending_mutation_restores_latest_version_in_same_inbox(opened,monkeypatch,mutation):
    paths,scope,model=opened
    from XBotv2.agentloop.api.contracts import INBOX
    inbox=scope.require(INBOX)
    await inbox.submit(InboxItem(id='edited',target=InboxTarget.NEXT_TURN,input=HumanInput(content='original version')),wake=False)
    import XBotv2.agentloop.impl.storage_projection as projection
    original=projection.project;failed=False
    def fail(c,thread,batch):
        nonlocal failed
        record,offset,length=batch[0]
        if not failed and record['kind']==('input_edited' if mutation=='edit' else 'input_retargeted') and paths.session('session').thread('main').rollout_file.stat().st_size>offset:
            failed=True
            raise sqlite3.OperationalError('pending mutation projection failure')
        return original(c,thread,batch)
    monkeypatch.setattr(projection,'project',fail)
    async def change():
        return await inbox.edit('edited','latest version') if mutation=='edit' else await inbox.retarget('edited',InboxTarget.NEXT_STEP)
    with pytest.raises(CommitUncertain):await change()
    await change()
    assert len(inbox.pending)==1
    assert inbox.pending[0].input.content==('latest version' if mutation=='edit' else 'original version')
    if mutation=='retarget':assert inbox.pending[0].target is InboxTarget.NEXT_STEP
    await scope.require(AGENT_LOOP).send_message('new primary','primary')
    async with asyncio.timeout(5):
        while scope.require(AGENT_LOOP).busy or scope.require(AGENT_LOOP).pending_input_count:await asyncio.sleep(.005)
    assert model.call_count==(2 if mutation=='edit' else 1)
    inputs=[m for m in scope.require(LOOP_STATE).history if m.kind=='human_input']
    assert [m.id for m in inputs]==['edited','primary']
    assert inputs[0].parts[0].text==('latest version' if mutation=='edit' else 'original version')

async def test_metadata_only_fork_publishes_independent_session_and_stays_blank(opened):
    paths,scope,model=opened
    manager=scope.root.require(SESSIONS)
    await manager.rename_session('session','metadata without chat')
    source=paths.session('session')
    assert not source.thread('main').rollout_file.exists()
    target=await manager.fork_session('session')
    assert (await manager.session_summary(target)).title=='metadata without chat'
    assert (await manager.session_summary(target)).blank
    assert paths.session(target).database_file.exists()
    assert not source.thread('main').rollout_file.exists()
    assert not (await scope.root.require(ARCHIVE).message_page(target,'main')).items

async def test_managed_cas_read_uses_standard_tool_and_readonly_sandbox(tmp_path):
    paths=RuntimePaths.from_data_dir(tmp_path/'data')
    model=MockLLM([{'content':'placeholder'}])
    scope=await thread_scope(paths=paths,session_id='managed',llm_override=model,extra_plugins=[{'id':'caption','config':{'auto':False}},{'id':'sandbox','config':{'external_read':'deny'}}])
    approval=None
    try:
        from XBotv2.core.api.artifacts import ArtifactKind
        from XBotv2.sandbox.api.models import SANDBOX
        from XBotv2.interactions.api.contracts import CLIENT_EVENTS
        from XBotv2.permissions.api.models import Allowed,PermissionRequest
        ref=(await scope.artifacts.put(ArtifactKind.TOOL_RESULT,b'managed CAS original\n'))
        path=scope.artifacts.model_path(ref)
        policy=scope.require(SANDBOX)
        assert not policy.check_filesystem_access('read',{'path':path})
        assert policy.check_filesystem_access('write',{'path':path})
        model.responses[:]=[{'tool_calls':[{'id':'managed-read','name':'read','args':{'path':path}}]},{'content':'done'}]
        async def approve():
            async with asyncio.timeout(5):
                while model.call_count<2:
                    for event in scope.require(CLIENT_EVENTS).pending_interactions():
                        if isinstance(event,PermissionRequest):scope.require(CLIENT_EVENTS).resolve(event.interaction_id,Allowed(scope='once'))
                    await asyncio.sleep(.005)
        approval=asyncio.create_task(approve())
        await scope.require(AGENT_LOOP).send_message('Read managed artifact','managed-input')
        await idle(scope.require(AGENT_LOOP));await approval
        tools=[message for message in scope.require(LOOP_STATE).history if message.kind=='tool']
        assert len(tools)==1 and tools[0].outcome.kind=='succeeded'
        assert 'managed CAS original' in tools[0].model_dump_json()
        assert (await scope.artifacts.read(ref))==b'managed CAS original\n'
    finally:
        if approval is not None:
            approval.cancel();await asyncio.gather(approval,return_exceptions=True)
        await scope.root.close()

async def test_transcript_pages_move_both_directions_from_record_anchor(opened):
    _, scope, _ = opened
    from XBotv2.core.api.messages import HumanInputMessage
    from XBotv2.core.api.parts import TextPart
    history = scope.require(LOOP_STATE).history
    await history.extend(HumanInputMessage(id=f"page-{i}", parts=(TextPart(text=str(i)),)) for i in range(8))
    archive = scope.root.require(ARCHIVE)
    middle = await archive.message_page("session", "main", limit=2, before_id="page-6")
    assert [item.id for item in middle.items] == ["page-4", "page-5"]
    older = await archive.message_page("session", "main", limit=2, cursor=middle.older_cursor)
    assert [item.id for item in older.items] == ["page-2", "page-3"]
    back = await archive.message_page("session", "main", limit=2, cursor=older.newer_cursor)
    assert [item.id for item in back.items] == ["page-4", "page-5"]
    newer = await archive.message_page("session", "main", limit=2, cursor=back.newer_cursor)
    assert [item.id for item in newer.items] == ["page-6", "page-7"]
    assert newer.newer_cursor is None
    anchored = await archive.message_page("session", "main", limit=2, after_id="page-3")
    assert [item.id for item in anchored.items] == ["page-4", "page-5"]

async def test_display_pages_bound_body_and_resolve_tool_args_across_pages(opened):
    from XBotv2.core.api.messages import AssistantMessage, ToolMessage
    from XBotv2.core.api.parts import TextPart, ReasoningPart
    from XBotv2.core.api.tools import ToolCall, ToolCallRef, ToolSucceeded, ToolOutput
    from XBotv2.core.api.domain import ToolTiming
    from XBotv2.tests.acp.test_adapter import _exchange

    _, scope, _ = opened
    large = "λ" * (1024 * 1024)
    history = scope.require(LOOP_STATE).history
    await history.extend((
        AssistantMessage(id="assistant-large", parts=(TextPart(text=large), ReasoningPart(text=large), ToolCall(id="call-1", name="example", args={"text": large})), exchange=_exchange()),
        ToolMessage(id="tool-large", call=ToolCallRef(id="call-1", name="example"), outcome=ToolSucceeded(output=ToolOutput(parts=(TextPart(text=large),))), timing=ToolTiming(duration_ms=1)),
    ))
    archive = scope.root.require(ARCHIVE)
    page = await archive.display_page("session", "main", limit=1)
    assert [item.id for item in page.items] == ["tool-large"]
    tool = page.items[0]
    assert tool.fields["args"].length > len(large)
    assert len(tool.fields["args"].preview) <= 512
    assert tool.fields["result"].length == len(large)
    assert len(tool.fields["result"].preview) <= 512
    chunk = await archive.display_body("session", "main", "tool-large", field="args", offset=512, limit=4096)
    assert chunk.content == json.dumps({"text": large}, ensure_ascii=False, indent=2)[512:512 + 4096]
    pieces = []
    offset = 0
    while True:
        result = await archive.display_body("session", "main", "tool-large", field="result", offset=offset, limit=16384)
        pieces.append(result.content)
        if result.next_offset is None:
            break
        offset = result.next_offset
    assert "".join(pieces) == large
    assert (await archive.message("session", "main", "assistant-large")).parts[2].args["text"] == large

async def test_display_tool_index_rebuilds_existing_rollout(tmp_path):
    from XBotv2.core.api.messages import AssistantMessage, ToolMessage
    from XBotv2.core.api.tools import ToolCall, ToolCallRef, ToolSucceeded, ToolOutput
    from XBotv2.core.api.domain import ToolTiming
    from XBotv2.core.api.timing import conversation_stats
    from XBotv2.tests.acp.test_adapter import _exchange

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    scope = await thread_scope(paths=paths, session_id="rebuild", llm_override=MockLLM())
    try:
        history = scope.require(LOOP_STATE).history
        await history.extend((
            AssistantMessage(id="assistant", parts=(ToolCall(id="call", name="read", args={"path": "文档"}),), exchange=_exchange()),
            ToolMessage(id="result", call=ToolCallRef(id="call", name="read"), outcome=ToolSucceeded(output=ToolOutput()), timing=ToolTiming(duration_ms=1)),
        ))
        expected_stats = conversation_stats(history)
    finally:
        await scope.root.close()
    with sqlite3.connect(paths.session("rebuild").database_file) as db:
        db.execute("DROP TABLE tool_call_owners")
        db.execute("DROP TABLE message_timing")
    resumed = await thread_scope(paths=paths, session_id="rebuild", mode="resume", llm_override=MockLLM())
    try:
        archive = resumed.root.require(ARCHIVE)
        page = await archive.display_page("rebuild", "main", limit=1)
        assert page.items[0].id == "result"
        assert "文档" in page.items[0].fields["args"].preview
        assert await archive.surface_stats("rebuild", "main") == (2, expected_stats)
        history = resumed.require(LOOP_STATE).history
        await history.replace_range(
            0, 2, (CompactionSummaryMessage(id="summary", summary="condensed"),),
            operation="compact", preserve_transcript=True,
        )
        assert await archive.surface_stats("rebuild", "main") == (1, conversation_stats(history))
        assert [message.id for message in await archive.surface("rebuild", "main")] == ["summary"]
    finally:
        await resumed.root.close()

async def test_display_pages_real_shell_text_artifact_without_changing_bytes(opened, tmp_path):
    import shlex
    import sys
    from XBotv2.agentloop.impl.tool_registry import ToolRegistry
    from XBotv2.agentloop.impl.tool_runtime import execute_tools
    from XBotv2.core.api.messages import AssistantMessage
    from XBotv2.core.api.tools import ToolCall, ToolSucceeded
    from XBotv2.coretools.impl.shell import shell_tools
    from XBotv2.jobs.impl.registry import JobRegistry
    from XBotv2.tests.acp.test_adapter import _exchange

    _, scope, _ = opened
    expected = b"A" * 4095 + "界".encode() + b"\xff" + ("尾".encode() * 3000)
    source = "import sys; sys.stdout.buffer.write(b'A'*4095+'界'.encode()+bytes([255])+('尾'.encode()*3000))"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    call = ToolCall(id="shell-call", name="shell", args={"command": command})
    registry = ToolRegistry()
    for tool in shell_tools(None, JobRegistry(), str(tmp_path), scope.artifacts, max_timeout_seconds=10):
        registry.register(tool)
    results = [result async for result in execute_tools([call], registry)]
    message = results[0].message
    assert isinstance(message.outcome, ToolSucceeded)
    artifact = message.outcome.output.artifacts[0]
    history = scope.require(LOOP_STATE).history
    await history.extend((AssistantMessage(id="shell-assistant", parts=(call,), exchange=_exchange()), message))
    archive = scope.root.require(ARCHIVE)
    display = await archive.display_page("session", "main", limit=1)
    assert display.items[0].artifacts[0].id == artifact.id
    pages = []
    offset = 0
    while True:
        page = await archive.display_body("session", "main", str(message.id), field=f"artifact:{artifact.id}", offset=offset, limit=4096)
        pages.append(page.content)
        if page.next_offset is None:
            break
        offset = page.next_offset
    assert "".join(pages) == expected.decode("utf-8", errors="replace")
    full = await archive.artifact("session", "main", artifact.id)
    assert b"".join([chunk async for chunk in full.content]) == expected

    from fastapi import FastAPI
    import httpx
    from XBotv2.agentloop.impl.archive_http import build_router
    from XBotv2.client import XBotClient
    app = FastAPI()
    app.include_router(build_router(sessions=scope.root.require(SESSIONS), archive=archive))
    async with XBotClient("http://test", transport=httpx.ASGITransport(app=app)) as client:
        assert await client.read_artifact("session", "main", artifact.id) == expected
        body = await client.read_display_body("session", "main", str(message.id), field=f"artifact:{artifact.id}", offset=4096)
        assert body.offset == 4096 and body.content.startswith("界")
