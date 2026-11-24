import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import update
from app.main import app
from app.storage import Session, Lease, acquire_lease, renew_lease, release_lease, initialize
from app.metrics import UsageMeter
from app.team import run_team, Business
from tests.test_api import fake_request, headers
from tests.test_team import ScriptedModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class DraftModel(ScriptedModel):
    def _generate(self,messages,stop=None,run_manager=None,**kwargs):
        if isinstance(messages[-1],ToolMessage):message=AIMessage(content='方案已准备，请用户确认；库存未改变。')
        else:
            supervisor='document_expert' in self.tool_names
            name='document_expert' if supervisor else 'create_draft'
            args={'query':'创建入库草稿'} if supervisor else {'kind':'INBOUND','warehouse_id':1,'lines':[{'productId':4,'locationId':3,'quantity':10}]}
            message=AIMessage(content='',tool_calls=[{'name':name,'args':args,'id':'draft-call'}])
        return ChatResult(generations=[ChatGeneration(message=message)])


def test_proposal_requires_user_confirmation_and_request_retry_is_replayed():
    writes=[]
    async def business(self,method,path,**kwargs):
        if method=='POST' and path=='/api/documents':
            writes.append(kwargs);return {'id':123}
        return await fake_request(self,method,path,**kwargs)
    with patch.object(Business,'request',business),patch.dict(os.environ,{'LLM_MODE':'live','LLM_API_KEY':'test-only','LLM_ROUTING':'supervisor'}),patch('langchain_openai.ChatOpenAI',return_value=DraftModel()),TestClient(app) as client:
        cid=client.post('/agent/conversations',json={'title':'确认自查'},headers=headers()).json()['id']
        body={'content':'创建入库草稿，商品4，库位3，仓库1，10件','request_id':'stable-request-123'}
        first=client.post(f'/agent/conversations/{cid}/chat',json=body,headers=headers())
        assert first.status_code==200 and not writes
        events=[json.loads(line[6:]) for line in first.text.splitlines() if line.startswith('data: ')]
        proposal=next(e for e in events if e['type']=='draft_proposal');pid=proposal['proposal_id']
        assert client.post(f'/agent/conversations/{cid}/drafts/{pid}/confirm',headers=headers('b')).status_code==404
        assert client.post(f'/agent/conversations/{cid}/chat',json=body,headers=headers()).text.count('"replayed": true')==1
        assert client.post(f'/agent/conversations/{cid}/chat',json={**body,'content':'改变数量'},headers=headers()).status_code==409
        for _ in range(2):
            result=client.post(f'/agent/conversations/{cid}/drafts/{pid}/confirm',headers=headers())
            assert result.status_code==200 and result.json()['id']==123 and not result.json()['stock_changed']
        assert len(writes)==2 and writes[0]['headers']==writes[1]['headers']=={'Idempotency-Key':'agent:'+pid}
        detail=client.get(f'/agent/conversations/{cid}',headers=headers()).json()
        assert len(detail['messages'])==2


def test_database_lease_coordinates_distinct_python_processes_and_fences_old_owner():
    initialize();cid='multi-process-test'
    release_lease(cid,'worker-a');release_lease(cid,'worker-b')
    code="from app.storage import acquire_lease; import sys; print(int(acquire_lease(sys.argv[1],sys.argv[2])))"
    children=[subprocess.Popen([sys.executable,'-c',code,cid,owner],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for owner in ['worker-a','worker-b']]
    results=[]
    for child in children:
        out,err=child.communicate(timeout=20);assert child.returncode==0,err;results.append(int(out.strip()))
    assert sorted(results)==[0,1]
    with Session() as db:db.execute(update(Lease).where(Lease.conversation_id==cid).values(expires_at=0));db.commit()
    assert acquire_lease(cid,'replacement')
    assert not renew_lease(cid,'worker-a') and not renew_lease(cid,'worker-b')
    release_lease(cid,'worker-a');assert not acquire_lease(cid,'intruder')
    release_lease(cid,'replacement');assert acquire_lease(cid,'new');release_lease(cid,'new')


def test_usage_unknown_is_not_zero_and_configured_cost_is_explicit():
    meter=UsageMeter();assert meter.event()['estimated_cost']=='0'
    meter.calls.count=1;assert meter.event()['input_tokens'] is None and meter.event()['estimated_cost'] is None
    meter.calls.reported=1;meter.tokens.usage_metadata={'test-model':{'input_tokens':100,'output_tokens':20,'total_tokens':120}}
    with patch.dict(os.environ,{'LLM_INPUT_PRICE_PER_MILLION':'2','LLM_OUTPUT_PRICE_PER_MILLION':'4','LLM_PRICE_CURRENCY':'TEST'}):
        assert meter.event()['estimated_cost']=='0.00028'


def test_exact_read_query_bypasses_live_model_and_reports_zero_tokens():
    events=[]
    async def emit(event):events.append(event)
    with patch.dict(os.environ,{'LLM_MODE':'live','LLM_ROUTING':'hybrid'}),patch.object(Business,'request',fake_request),patch('langchain_openai.ChatOpenAI',side_effect=AssertionError('Should not instantiate model')):
        answer=asyncio.run(run_team('当前库存有哪些？',[{'role':'user','content':'当前库存有哪些？'}],'Bearer a',emit))
    assert '充电器' in answer
    usage=next(e for e in events if e['type']=='usage')
    assert usage['route']=='direct:inventory' and usage['model_calls']==0 and usage['input_tokens']==0 and usage['tool_calls']==1


def test_partial_provider_usage_is_unknown_and_model_call_budget_stops_extra_calls():
    import pytest
    from app.metrics import Calls
    meter=UsageMeter();meter.calls.count=2;meter.calls.reported=1
    meter.tokens.usage_metadata={'partial':{'input_tokens':100,'output_tokens':20,'total_tokens':120}}
    assert not meter.event()['usage_complete'] and meter.event()['input_tokens'] is None and meter.event()['estimated_cost'] is None
    with patch.dict(os.environ,{'LLM_MAX_CALLS_PER_REQUEST':'2'}):
        calls=Calls();calls.on_chat_model_start();calls.on_chat_model_start()
        with pytest.raises(ValueError,match='上限'):calls.on_chat_model_start()
        assert calls.count==2


def test_disconnect_with_full_stream_queue_releases_database_lease():
    from app.main import chat,Chat
    async def flood(question,history,token,emit):
        try:
            for _ in range(250):await emit({'type':'answer_delta','text':'x'})
        finally:await emit({'type':'usage','model_calls':0})
    with patch.object(Business,'request',fake_request),patch('app.main.run_team',flood),TestClient(app) as client:
        cid=client.post('/agent/conversations',json={'title':'拥塞取消'},headers=headers()).json()['id']
        async def scenario():
            response=await chat(cid,Chat(content='库存'),authorization='Bearer a');iterator=response.body_iterator
            await anext(iterator);await asyncio.sleep(.1)
            await asyncio.wait_for(iterator.aclose(),timeout=2)
        asyncio.run(scenario())
        assert acquire_lease(cid,'after-disconnect');release_lease(cid,'after-disconnect')


def test_backend_value_error_details_are_not_streamed_or_persisted():
    marker='PRIVATE_BACKEND_DETAIL_DO_NOT_EXPOSE'
    async def private_failure(*args,**kwargs):raise ValueError(marker)
    with patch.object(Business,'request',fake_request),patch('app.main.run_team',private_failure),TestClient(app) as client:
        cid=client.post('/agent/conversations',json={'title':'错误脱敏'},headers=headers()).json()['id']
        response=client.post(f'/agent/conversations/{cid}/chat',json={'content':'库存'},headers=headers())
        assert '"type": "error"' in response.text
        assert marker not in response.text
        assert marker not in client.get(f'/agent/conversations/{cid}',headers=headers()).text
