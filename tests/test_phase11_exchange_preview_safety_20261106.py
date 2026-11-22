from __future__ import annotations

import shutil
import subprocess
import unittest


class ExchangePreviewSafetyTests(unittest.TestCase):
    def test_preview_never_promotes_cached_or_simulated_status(self) -> None:
        node = shutil.which('node')
        self.assertIsNotNone(node, 'node is required')
        harness = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source=fs.readFileSync('apps/web/index.html','utf8');
const stale=[
 {id:'acc-bingx-vst',exchange:'BingX',name:'BingX VST',enabled:true,status:'connected',latency:28,lastTest:'2026-09-27 19:42',credentialConfigured:true},
 {id:'acc-binance-demo',exchange:'Binance',name:'Binance Demo',enabled:true,status:'connected',latency:42,lastTest:'2026-09-27 19:41',credentialConfigured:true},
 {id:'acc-bybit-paper',exchange:'Bybit',name:'Bybit Paper',enabled:true,status:'connected',latency:36,lastTest:'2026-09-27 19:40',credentialConfigured:true},
 {id:'off',exchange:'OKX',name:'OKX Demo',enabled:false,status:'disconnected',latency:null,lastTest:null,credentialConfigured:false},
];
const notices=[], state={lang:'ru',defaultExchangeAccount:'acc-bingx-vst',exchangeAccounts:stale,exchangeTestingIds:new Set()};
const context=vm.createContext({state,console,
  pill:key=>`[badge:${key}]`,xt:key=>key,t:key=>key,
  rt:key=>`[read-model:${key}]`,esc:value=>String(value),
  envLabel:()=> 'preview-env',mini:(key,value)=>`[${key}:${value}]`,
  activeExchangeAccounts:()=>state.exchangeAccounts.filter(a=>a.enabled),
  defaultAccount:()=>state.exchangeAccounts[0],normalizeExchangeSelection:()=>{},
  toastText:x=>notices.push(x),persistExchangeAccounts:()=>{throw Error('unexpected persistence')},
  render:()=>{throw Error('unexpected render')},setTimeout:()=>{throw Error('fake test timer used')},
});
for(const name of ['connectionBadge','exchangeListV8','exchangeSummary','exchangeRows','testExchange','testAllExchanges']){
  const line=source.split('\n').find(x=>x.startsWith('function '+name+'('));
  assert(line,`active function ${name} missing`);vm.runInContext(line,context);
}
const before=JSON.stringify(stale);
for(const account of stale) assert.equal(context.connectionBadge(account),'[badge:unknown]');
const list=context.exchangeListV8();
assert(list.includes('Binance Demo') && list.includes('app.demoData'));
for(const value of ['[badge:connected]','28 ms','42 ms','36 ms']) assert(!list.includes(value),value);
const table=context.exchangeRows();
for(const value of ['[badge:connected]','42 ms','2026-09-27 19:41','pill good','configured</span>']) assert(!table.includes(value),value);
assert(table.includes('[badge:unknown]'));
assert(context.exchangeSummary().includes('[status.connected:—]'));
context.testExchange('acc-binance-demo');
assert.equal(notices.pop(),'[read-model:unavailable]');
context.testAllExchanges();assert.equal(notices.pop(),'[read-model:unavailable]');
context.testExchange('off');assert.equal(notices.pop(),'disabledTest');
assert.equal(JSON.stringify(stale),before,'cached account data must not be mutated');
const line=source.split('\n').find(x=>x.startsWith('const EXI='));
const catalog=JSON.parse(line.slice('const EXI='.length,-1));
for(const lang of ['en','ru','de','fr','es','zh-CN','hi']){
 assert(catalog[lang].previewNotice && catalog[lang].previewNotice.length>30,lang);
}
assert(catalog.ru.previewNotice.includes('не проверено'));
assert(catalog.en.previewNotice.includes('not verified'));
console.log('EXCHANGE_PREVIEW_UNTRUSTED_STATUS=PASS');
'''
        result = subprocess.run(
            [node, '-e', harness], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('EXCHANGE_PREVIEW_UNTRUSTED_STATUS=PASS', result.stdout)


if __name__ == '__main__':
    unittest.main()
