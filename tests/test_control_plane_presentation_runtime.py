import shutil
import subprocess


def test_active_presentation_runtime_isolation_filters_and_polling() -> None:
    node = shutil.which("node")
    assert node
    harness = r'''
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const values = new Map([['nexus:v7:workspace','legacy-private']]);
let timers=new Map(),nextId=0;
const window={localStorage:{getItem:k=>values.get(k)??null,setItem:(k,v)=>values.set(k,v)},
 setTimeout:(fn,ms)=>{const id=++nextId;timers.set(id,{fn,ms});return id;},clearTimeout:id=>timers.delete(id)};
const context=vm.createContext({window,console});
vm.runInContext(fs.readFileSync('apps/web/compiled/presentation_runtime.js','utf8'),context);
const api=window.nexusPresentationRuntime;
assert.equal(api.storage.get('nexus:v7:workspace','default'),'default');
api.storage.set('private','anonymous');
const alice={authenticated:true,subject:'alice',workspaceId:'tenant-a'};
api.storage.selectSession(alice);api.storage.set('private','alice-only');
assert.equal(api.storage.get('nexus:v7:workspace','default'),'default');
api.storage.selectSession({...alice,subject:'bob'});assert.equal(api.storage.get('private','none'),'none');
api.storage.selectSession({...alice,workspaceId:'tenant-b'});assert.equal(api.storage.get('private','none'),'none');
api.storage.selectSession(alice);assert.equal(api.storage.get('private','none'),'alice-only');
api.storage.selectSession(null);assert.equal(api.storage.get('private','none'),'none');
api.storage.selectSession({subject:'alice',workspaceId:'tenant-a'});assert.equal(api.storage.get('private','none'),'none');
const rows=[{symbol:'BTC-USDT',quantity:'2',side:'LONG'},{symbol:'ETH-USDT',quantity:'10',side:'SHORT'},{symbol:'BTC-USDT',quantity:'5',side:'SHORT'}];
const fields=['symbol','quantity','side'];
const result=api.projectRows(rows,{scope:'BTC-USDT',filter:'quantity>=2',sort:'quantity:desc',columns:'quantity,symbol'},'',fields,['symbol']);
assert.equal(JSON.stringify(result.rows.map(x=>x.quantity)),JSON.stringify(['5','2']));
assert.equal(JSON.stringify(result.columns),JSON.stringify(['quantity','symbol']));
assert.equal(rows[0].quantity,'2');
assert.equal(api.projectRows(rows,{scope:'linked'},'ETH-USDT',fields,['symbol']).rows.length,1);
for(const cfg of [{filter:'__proto__=x'},{filter:'quantity>>>3'},{columns:'unknown'},{sort:'quantity:invalid'}]) assert(api.projectRows(rows,cfg,'',fields,['symbol']).error);
const now=Date.parse('2026-11-04T12:00:00Z');
const recent=[{symbol:'BTC-USDT',updated_at:'2026-11-04T11:59:00Z'},{symbol:'BTC-USDT',updated_at:'2026-11-03T12:00:00Z'},{symbol:'BTC-USDT',updated_at:'2026-11-05T12:00:00Z'}];
assert.equal(api.projectRows(recent,{timeframe:'1H'},'', ['symbol','updated_at'],['symbol'],'updated_at',now).rows.length,1);
assert.equal(api.refreshDelay([{refresh:'30s'},{refresh:'5s'}]),5000);
(async()=>{
 let calls=0, release;
 const poller=api.createPoller(()=>{calls++;return new Promise(resolve=>{release=resolve;});},()=>5000);
 const first=[...timers.values()][0];timers.clear();const running=first.fn();
 assert.equal(calls,1);poller.reschedule();assert.equal(timers.size,0);
 poller.stop();release();await running;await Promise.resolve();assert.equal(timers.size,0);
 let failures=0;
 const retry=api.createPoller(async()=>{failures++;throw Error('offline');},()=>1000);
 const second=[...timers.values()][0];timers.clear();second.fn();await new Promise(setImmediate);
 assert.equal(failures,1);assert.equal(timers.size,1);retry.stop();
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_active_control_plane_scripts_are_checked() -> None:
    from scripts.check_control_plane_javascript import main
    assert main() == 0


def test_active_widget_renderer_uses_scoped_context_and_preferences() -> None:
    node = shutil.which("node")
    assert node
    harness = r'''
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('apps/web/index.html','utf8');
const context=vm.createContext({window:{},state:{lang:'ru',contextSymbol:'BTC-USDT',workspace:[{contextGroup:'group-a'},{contextGroup:'group-b'}]},
 contextDeliveriesByWidget:{},operational:{positions:[{symbol:'BTC-USDT',quantity:2,side:'LONG'},{symbol:'ETH-USDT',quantity:10,side:'SHORT'}]},
 operationalError:null,esc:v=>String(v).replace(/[<>&]/g,'_'),rt:k=>k,t:k=>k});
vm.runInContext(fs.readFileSync('apps/web/compiled/presentation_runtime.js','utf8'),context);
for(const name of ['widgetPreferenceMessage','widgetTable','widgetPreview','activeLinkedContextGroups']){
 const match=source.match(new RegExp('function '+name+'\\([^]*?^}', 'm'));assert(match,name);vm.runInContext(match[0],context);
}
let html=context.widgetPreview({id:'one',key:'positions',cfg:{scope:'linked',columns:'symbol,quantity'}});
assert(html.includes('BTC-USDT'));assert(!html.includes('ETH-USDT'));
context.contextDeliveriesByWidget.one={key:'instrument_id',value:'ETH-USDT'};
html=context.widgetPreview({id:'one',key:'positions',cfg:{scope:'linked',columns:'quantity',filter:'quantity>5'}});
assert(html.includes('10'));assert(!html.includes('BTC-USDT'));assert(!html.includes('<td>ETH-USDT</td>'));
assert.equal(JSON.stringify(context.activeLinkedContextGroups()),JSON.stringify(['group-a','group-b']));
assert(source.indexOf('let canonicalContextSequence=0;')<source.indexOf('function bind(){'));
'''
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
