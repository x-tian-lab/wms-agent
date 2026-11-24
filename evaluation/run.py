"""Repeatable offline policy/fixture evaluation, separate from live model quality."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app.team import Business,run_team

async def evaluate(cases):
    results=[]
    for case in cases:
        events=[];calls=[]
        async def emit(event):events.append(event)
        async def business(self,method,path,**kwargs):
            assert method=='GET','Evaluation must never write business data'
            calls.append({'path':path,**kwargs})
            return [{'product_name':'评测商品','quantity':100,'frozen':20,'available':80}] if path=='/api/inventory' else [] if path in {'/api/alerts','/api/events'} else {'items':[],'total':0} if '/documents' in path else {'trend':[],'inventoryRows':1}
        with patch.dict(os.environ,{'LLM_MODE':'offline','LLM_ROUTING':'hybrid'}),patch.object(Business,'request',business):
            answer=await run_team(case['question'],[{'role':'user','content':case['question']}],'Bearer fixture-only',emit)
        usage=next(e for e in events if e['type']=='usage');tools=[e['tool'] for e in events if e['type']=='tool_start']
        checks={'tools':tools==case['tools'],'route':usage['route']==case['route'],'no_model':usage['model_calls']==0,'answer':case.get('contains','') in answer,
                'period':not case.get('days') or any(c.get('params',{}).get('days')==case['days'] for c in calls),
                'status':not case.get('status') or any(c.get('params',{}).get('status')==case['status'] for c in calls)}
        results.append({'id':case['id'],'passed':all(checks.values()),'checks':checks,'usage':usage})
    return {'kind':'offline-policy-and-fixture-evaluation','not_live_model_quality':True,'cases':len(results),'passed':sum(r['passed'] for r in results),'results':results}

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,default=ROOT/'evaluation/result.json');args=parser.parse_args()
    result=asyncio.run(evaluate(json.loads((ROOT/'evaluation/cases.json').read_text(encoding='utf-8'))))
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k!='results'}));sys.exit(0 if result['passed']==result['cases'] else 1)
