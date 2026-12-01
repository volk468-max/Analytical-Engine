// Optional in-process smoke test. Not a substitute for server PostgreSQL16/18 CI.
const { PGlite } = await import(process.env.ALPHA_PGLITE_MODULE || '@electric-sql/pglite');
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
const db=new PGlite();
const root=new URL('../../',import.meta.url).pathname;
const files=['research/daily_shadow/sql/001_isolated.sql','research/daily_shadow/sql/002_contract_hardening.sql','research/daily_shadow/sql/003_research_forecast.sql',...['004_operations.sql','005_diagnostics.sql','006_vol.sql','007_risk_forecast.sql','008_ensemble.sql','009_market_precursors.sql','010_portfolio_avgo.sql','011_alpha_full.sql','012_alpha_full_price.sql','013_alpha_full_price_universe25.sql','014_payload_retention.sql'].map(s=>'research/daily_shadow_live/'+s)];
// PGlite's disposable default database is postgres; adapt the isolated-name
// guard only in this test's in-memory SQL string. Repository SQL stays unchanged.
for(const f of files){await db.exec(readFileSync(root+'/'+f,'utf8').replaceAll("'alpha_shadow_research'", "'postgres'"));}
console.log('All 14 migrations applied', (await db.query('select version()')).rows[0]);
const cid=randomUUID();
const permit={provider:'SYNTHETIC',scope:'FIXTURE_ONLY',paid:true,reviewer_evidence:'SYNTHETIC',operator_class:'SYNTHETIC',total_monthly_usd:'0',access_until:'2035-01-01',raw_until:'2035-01-01',raw_storage:true,hash_metadata_retention:true,nonreconstructible_forecasts_retention:true,cloud:true,backups:true,finalization_verified:true};
await db.query('select alpha_research_v3.register_contract($1,$2::jsonb)',[cid,JSON.stringify(permit)]);
const save=async rev=>(await db.query("select alpha_research_v3.save_payload($1,$2,$3,'2034-01-01',$4) id",[randomUUID(),cid,new Uint8Array(1000).fill(42),rev])).rows[0].id;
const first=await save('original');
if(await save('original')!==first)throw Error('DEDUP');
const second=await save('correction');
const unused=await save('unused');
const model=randomUUID(),forecast=randomUUID();
await db.query("insert into alpha_shadow_v1.audit_events(id,kind,event_key,body_text,body,record_hash) values($1,'model',$2,'{}','{}',$2)",[model,model]);
await db.query("insert into alpha_shadow_v1.model_registry values($1,'SYNTHETIC','ONE')",[model]);
const journal=async(id,kind,body)=>{const j=JSON.stringify(body);await db.query('insert into alpha_research_v3.journal(id,event_key,kind,body_text,body,record_hash) values($1,$2,$3,$4::text,$4::text::jsonb,$2)',[id,id,kind,j]);};
await journal(forecast,'FORECAST',{});
await db.query("insert into alpha_research_v3.forecasts values($1,$2,$3,'2025-01-02','AMD','CLOSE',5,10,'SYNTHETIC','RESEARCH_FORECAST',.5,null,'MODEL_NOT_VALIDATED','TRAINING_REPLAY_NOT_PIT','2025-01-03','2025-01-20',$4)",[forecast,cid,model,first]);
await journal(randomUUID(),'CORRECTION',{forecast_id:forecast,replacement_payload_ref:second});
await db.query("update alpha_licensed_v3.payloads set archived_at=now()-interval '8 days' where contract_id=$1",[cid]);
const expire=async()=>(await db.query('select alpha_research_v3.expire_payloads() n')).rows[0].n;
if(await expire()!==1)throw Error('PENDING_RETENTION');
const outcome=async status=>{const id=randomUUID();await journal(id,'OUTCOME',{});await db.query('insert into alpha_research_v3.outcomes values($1,$2,$3,$4)',[id,forecast,status,status==='MATURED'?true:null]);};
await outcome('MATURED');await outcome('UNRESOLVED');
if(await expire()!==0)throw Error('LATEST_UNRESOLVED');
await outcome('MATURED');
if(await expire()!==2)throw Error('MATURE_DELETE');
const third=await save('repack');
const small=new Uint8Array(50).fill(3),large=new Uint8Array(1000).fill(42);
const repack=(await db.query('select alpha_research_v3.repack_payload($1,$2,$3) ok',[third,large,small])).rows[0].ok;
if(!repack)throw Error('REPACK');
if((await db.query('select alpha_research_v3.repack_payload($1,$2,$3) ok',[third,large,small])).rows[0].ok)throw Error('CAS');
console.log('PASS dedup, pending/correction protection, latest UNRESOLVED protection, mature deletion, repack CAS');
await db.close();
