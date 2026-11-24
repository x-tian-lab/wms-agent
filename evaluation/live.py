"""Opt-in paid, read-only tool evaluation; never claims fixture scores are model quality."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app.team import Business,run_team

async def main(args):
    cases=[c for c in json.loads((ROOT/'evaluation/cases.json').read_text(encoding='utf-8')) if c['tools']][:args.max_cases]
    original=Business.request;rows=[]
    for profile in ['supervisor','hybrid'] if args.profile=='both' else [args.profile]:
        for case in cases:
            events=[];calls=[]
            async def emit(event):events.append(event)
            async def read_only(self,method,path,**kwargs):
                if method!='GET':raise ValueError('评测禁止写业务数据')
                calls.append({'path':path,'params':kwargs.get('params',{})})
                return await original(self,method,path,**kwargs)
            error=None
            try:
                with patch.dict(os.environ,{'LLM_MODE':'live','LLM_ROUTING':profile}),patch.object(Business,'request',read_only):
                    await run_team(case['question'],[{'role':'user','content':case['question']}],os.environ['EVAL_AUTHORIZATION'],emit)
            except Exception as exc:error=type(exc).__name__
            tools=[e['tool'] for e in events if e['type']=='tool_start'];usage=next((e for e in events if e['type']=='usage'),None)
            correct=set(tools)==set(case['tools']) and (not case.get('days') or any(c['params'].get('days')==case['days'] for c in calls)) and (not case.get('status') or any(c['params'].get('status')==case['status'] for c in calls))
            rows.append({'id':case['id'],'profile':profile,'passed_tool_contract':correct and not error,'error':error,'usage':usage})
    return {'kind':'live-read-only-tool-contract-and-usage','semantic_answer_quality':'requires-human-review','results':rows}

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--allow-paid',action='store_true');parser.add_argument('--max-cases',type=int,default=3);parser.add_argument('--profile',choices=['supervisor','hybrid','both'],default='both');parser.add_argument('--output',type=Path,default=ROOT/'evaluation/live-result.json');args=parser.parse_args()
    if not args.allow_paid:parser.error('Explicit --allow-paid is required; this can incur provider charges')
    if not 1<=args.max_cases<=24:parser.error('--max-cases must be 1..24')
    if not os.getenv('LLM_API_KEY') or not os.getenv('EVAL_AUTHORIZATION'):parser.error('Configure LLM_API_KEY and EVAL_AUTHORIZATION locally; never paste them into chat')
    result=asyncio.run(main(args));args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps({'runs':len(result['results']),'passed_tool_contract':sum(r['passed_tool_contract'] for r in result['results'])}))
