from __future__ import annotations

import shutil
import subprocess
import unittest


class ReconciliationDisplayTests(unittest.TestCase):
    def test_unknown_zero_is_not_presented_as_a_confirmed_clear_state(self) -> None:
        node = shutil.which('node')
        self.assertIsNotNone(node, 'node is required')
        harness = r'''
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('apps/web/index.html','utf8');
const context=vm.createContext({
 state:{lang:'ru'},operational:null,
 esc:value=>String(value),t:key=>`T:${key}`,rt:key=>`RT:${key}`,
 fmtTime:value=>`TIME:${value}`,pageHead:()=>'',btn:()=>'',
 genericMetrics:rows=>JSON.stringify(rows),panel:(key,body)=>`[${key}]${body}`,
});
function oneLine(prefix){const s=source.split('\n').find(x=>x.startsWith(prefix));assert(s,prefix);return s;}
function block(name){const m=source.match(new RegExp('function '+name+'\\([^]*?^}', 'm'));assert(m,name);return m[0];}
vm.runInContext(oneLine('const RECON_LAST_MATCH='),context);
for(const name of ['reconciliationPresentation','widgetPreview'])vm.runInContext(block(name),context);
for(const name of ['reconciliationLastMatchText','reconList','reconciliation'])vm.runInContext(oneLine('function '+name+'('),context);
function set(state,count,last,rows){context.operational={reconciliation_state:state,reconciliation_discrepancy_count:count,reconciliation_last_sync:last,reconciliation_discrepancies:rows};}
const date='2026-11-07T08:00:00Z';
for(const state of ['UNKNOWN','STALE','DEGRADED','UNAVAILABLE','DISCREPANCY']){
 set(state,0,null,[]);
 let model=context.reconciliationPresentation(context.operational);
 assert.equal(model.displayCount,'—',state);assert.equal(model.confirmedEmpty,false,state);
 for(const html of [context.reconList(),context.reconciliation(),context.widgetPreview({id:'w',key:'reconciliation',cfg:{}})]){
  assert(!html.includes('расхождений нет'),state);assert(!html.includes('T:detail.noDiscrepancies'),state);
 }
 set(state,0,date,[]);assert.equal(context.reconciliationPresentation(context.operational).displayCount,'—',state);
}
for(const invalid of [null,undefined,'invalid','']){
 set('MATCHED',0,invalid,[]);
 assert.equal(context.reconciliationPresentation(context.operational).displayCount,'—');
}
set('MATCHED',0,date,null);assert.equal(context.reconciliationPresentation(context.operational).displayCount,'—');
set('MATCHED',0,date,[{kind:'ORDER_DRIFT',symbol:'BTC-USDT',observed_at:date}]);
assert.equal(context.reconciliationPresentation(context.operational).displayCount,'—');
assert(!context.reconciliation().includes('расхождений нет'));
set('MATCHED',0,date,[]);
assert.equal(context.reconciliationPresentation(context.operational).displayCount,'0');
assert(context.reconList().includes('По последней сверке расхождений нет'));
assert(context.reconciliation().includes('По последней сверке расхождений нет'));
assert(context.widgetPreview({id:'w',key:'reconciliation',cfg:{}}).includes('<b>0</b>'));
set('DISCREPANCY',2,date,[{kind:'POSITION_DRIFT',symbol:'BTC-USDT',venue_id:'BINGX',observed_at:date}]);
assert.equal(context.reconciliationPresentation(context.operational).displayCount,'2');
assert(context.reconciliation().includes('POSITION_DRIFT'));
assert(!context.reconciliation().includes('расхождений нет'));
set('UNKNOWN',2,null,[]);assert.equal(context.reconciliationPresentation(context.operational).displayCount,'2');
set('UNKNOWN',-1,null,[]);assert.equal(context.reconciliationPresentation(context.operational).displayCount,'—');
console.log('RECONCILIATION_DISPLAY_FAIL_CLOSED=PASS');
'''
        result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('RECONCILIATION_DISPLAY_FAIL_CLOSED=PASS', result.stdout)


if __name__ == '__main__':
    unittest.main()
