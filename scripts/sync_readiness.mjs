// Bundle the exact GoblinCodex timer implementation instead of duplicating game rules.
// Usage: node scripts/sync_readiness.mjs ../goblincodex <verified commit SHA>
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { readFile } from 'node:fs/promises';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
const root = resolve(process.argv[2] ?? '../goblincodex');
const revision = process.argv[3];
if (!/^[a-f0-9]{40}$/.test(revision ?? '')) throw new Error('Provide verified GoblinCodex commit SHA');
// The normal path requires the exact clean checked-out commit. Recovery worktrees
// may have the verified commit tree staged but not the commit object locally.
const git = (...args) => execFileSync('git',['-C',root,...args],{encoding:'utf8'}).trim();
const tree = process.argv[4] ?? git('rev-parse',revision+'^{tree}');
if (!/^[a-f0-9]{40}$/.test(tree) || git('write-tree') !== tree || git('diff','--name-only')) {
  throw new Error('Checkout does not match the verified source tree');
}
const require = createRequire(resolve(root, 'package.json'));
const esbuild = require('esbuild');
const here = dirname(fileURLToPath(import.meta.url));
const out = resolve(here, '../readiness/engine.mjs');
const entry = `
import { notificationReadiness } from './src/lib/farm-economy';
import { createInterface } from 'node:readline';
const rl = createInterface({input:process.stdin,crlfDelay:Infinity});
for await (const line of rl) {
  try {
    const {snapshot,now} = JSON.parse(line);
    if (!snapshot?.farm || typeof snapshot.farm !== 'object' || !Number.isFinite(now)) throw Error('Invalid snapshot');
    const {timers} = notificationReadiness(snapshot.farm, now, Number(snapshot.nft_id??snapshot.id));
    process.stdout.write(JSON.stringify({timers})+'\\n');
  } catch { process.stdout.write(JSON.stringify({error:'projection failed'})+'\\n'); }
}
`;
const preserve = 'const time=at!==null&&at<=now?0:at===null?null:Math.ceil(at/1000)*1000;';
const patched = 'const time=at===null?null:Math.ceil(at/1000)*1000;';
await esbuild.build({
  stdin:{contents:entry,resolveDir:root,sourcefile:'notification-readiness.mts',loader:'ts'},
  outfile:out,bundle:true,platform:'node',format:'esm',target:'node22',
  minify:true,legalComments:'none',banner:{js:`// Generated from GoblinCodex ${revision} (tree ${tree}); regenerate using scripts/sync_readiness.mjs`},
  plugins:[{name:'readiness-adapter',setup(build){
    build.onLoad({filter:/[/\\\\]farm-readiness\.ts$/},async args=>{
      const source=await readFile(args.path,'utf8');
      if(!source.includes(preserve)) throw new Error('Timer aggregation contract changed');
      return {contents:source.replace(preserve,patched),loader:'ts',resolveDir:dirname(args.path)};
    });
    build.onLoad({filter:/[/\\\\]farm-economy\.ts$/},async args=>{
      const source=await readFile(args.path,'utf8');
      const match=source.match(/const world=farmWorld\(f\),calculator=calculatorData\(f,now,world\),v=obj\(f.vip\);\s+const vip=[^\n]+;\s+const readiness=buildReadiness\(f,now,\{[^\n]+\},farmId\);/);
      if(!match) throw new Error('Readiness setup contract changed');
      return {contents:source+'\nexport function notificationReadiness(f:Obj,now:number,farmId?:number){'+match[0]+'return readiness;}\n',loader:'ts',resolveDir:dirname(args.path)};
    });
  }}]
});
