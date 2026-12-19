// Exercise the actual settings handler with DOM controls, not a parallel implementation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../cockpit_review_panel/v2.js'), 'utf8');
const handler = source.slice(source.indexOf('function schedulePreview(){'), source.indexOf('\nasync function previewPendingRecovery'));
assert.ok(handler.length > 500);
function scenario({write=false, sync=true, hours=3, selectedHours=hours, notify=true, selectedNotify=notify, checked=sync, managedCadence=true}={}) {
  const controls = {hours:{value:String(selectedHours)},notify:{checked:selectedNotify},syncScheduled:{checked}};
  const messages=[], dialogs=[];
  const context = {env:{writesEnabled:write},currentSchedule:{enabled:true,hours,notify,syncLabels:sync,managedCadence},
    $:id=>controls[id],notify:msg=>messages.push(msg),modal:(...args)=>dialogs.push(args),btn:()=>''};
  vm.runInNewContext(handler+'\nschedulePreview();',context);
  return {pending:context.currentSchedule.pending,messages,dialogs};
}
assert.equal(scenario().pending, undefined, 'unchanged read-only settings must not disable synchronization');
for(const changes of [{selectedHours:6},{selectedNotify:false}]) {
  const result=scenario(changes);
  assert.equal(result.pending.syncLabels,null,'read-only changes explicitly preserve saved consent');
  assert.ok(result.dialogs[0][1].includes('保留已保存的标签同步状态'));
}
assert.equal(scenario({sync:false,selectedHours:6}).pending.syncLabels,null);
assert.equal(scenario({selectedHours:0}).pending.syncLabels,false);
assert.equal(scenario({write:true,checked:false}).pending.syncLabels,false);
assert.equal(scenario({write:true,sync:false,checked:true}).pending.confirmLabels,'sync-all-reviewed-labels');
assert.equal(scenario({managedCadence:false}).pending.syncLabels,null,'legacy sync task can be explicitly resaved');
assert.equal(scenario({managedCadence:false,sync:false}).pending.syncLabels,null,'legacy read-only task can be explicitly resaved');
console.log('Schedule UI consent regression checks passed.');
