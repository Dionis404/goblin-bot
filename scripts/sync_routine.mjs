// Bundle the same routine projection used by the GoblinCodex personal cabinet.
// Pass an exact verified source revision and tree, never an arbitrary checkout.
import {execFileSync} from 'node:child_process';
import {createRequire} from 'node:module';
import {resolve,dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
const root=resolve(process.argv[2]??'../goblincodex'),revision=process.argv[3],tree=process.argv[4];
const git=(...args)=>execFileSync('git',['-C',root,...args],{encoding:'utf8'}).trim();
if(!/^[a-f0-9]{40}$/.test(revision??'')||!/^[a-f0-9]{40}$/.test(tree??'')||git('write-tree')!==tree||git('diff','--name-only'))throw Error('Checkout does not match the verified source tree');
const require=createRequire(resolve(root,'package.json')),esbuild=require('esbuild');
await esbuild.build({stdin:{contents:`
import {buildRoutineAlerts} from './src/lib/routine-notifications';
import {createInterface} from 'node:readline';
const rl=createInterface({input:process.stdin,crlfDelay:Infinity});
for await(const line of rl){
 try{const {snapshot,now}=JSON.parse(line);if(!snapshot?.farm||!Number.isFinite(now))throw Error('invalid');
 process.stdout.write(JSON.stringify({routine:buildRoutineAlerts(snapshot.farm,now)})+'\\n');}
 catch{process.stdout.write(JSON.stringify({error:'projection failed'})+'\\n');}
}`,resolveDir:root,sourcefile:'routine-alerts.mts',loader:'ts'},outfile:resolve(dirname(fileURLToPath(import.meta.url)),'../readiness/routine.mjs'),bundle:true,platform:'node',format:'esm',target:'node22',minify:true,legalComments:'none',banner:{js:`// Generated from GoblinCodex ${revision} (tree ${tree}); scripts/sync_routine.mjs`}});
