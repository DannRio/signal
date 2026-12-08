const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const path=require('node:path');

(async()=>{
 const browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1440,height:1100},acceptDownloads:true});
 const page=await context.newPage(),errors=[],requests=[];
 page.on('pageerror',error=>errors.push(error.message));
 async function assertDetailSpacing(){
  const rows=await page.evaluate(()=>['monitorDetails','storageDetails'].flatMap(id=>{
   const cells=Array.from(document.getElementById(id).children);
   return cells.filter((_,index)=>index%2===0).map((label,index)=>{
    const value=cells[index*2+1],labelRect=label.getBoundingClientRect(),valueRect=value?.getBoundingClientRect();
    return {id,label:label.textContent,value:value?.textContent,
     gap:valueRect?valueRect.left-labelRect.right:null,
     sameRow:valueRect?Math.abs(valueRect.top-labelRect.top)<1:false};
   });
  }));
  assert.equal(rows.length,10,JSON.stringify(rows));
  for(const row of rows)assert.ok(row.value&&row.sameRow&&row.gap>=8,JSON.stringify(row));
 }
 let running=false,backedUp=false,campaignFrozen=false;
 const stamp='2026-12-03T12:00:00Z',unsafe='source <img src=x onerror=alert(1)>';
 function status(){return {
  monitor:{state:running?'running':'stopped',running,heartbeat_at:stamp,last_success_at:stamp,last_quote_at:stamp,scan_count:12,last_error:unsafe},
  storage:{status:'degraded',database:{physical_bytes:1048576,free_space_bytes:20*1024**3,journal_mode:'wal',synchronous:'FULL'},
   scans:{count:12,oldest_retained_at:stamp,retention_backlog:false},backup_due:!backedUp,
   last_successful_backup:backedUp?{created_at:stamp}:null,last_verified_restore:backedUp?{verified:true,verified_at:stamp,restored_to:'C:\\isolated-restore.sqlite3',protected_records_match:true}:{verified:true,verified_at:stamp,restored_to:null,protected_records_match:true},
   runtime:{version:'3.53.1'},warnings:[{code:'fixture',message:unsafe}]},
  maintenance:{local_error:null,last_record:null},alerts:{counts:{retry:1,expired:2},pending:1},execution_enabled:false};}
 await page.route('**/v1/operations/status',route=>route.fulfill({json:status()}));
 await page.route('**/v1/monitor/start',async route=>{requests.push(route.request().postDataJSON());running=true;await route.fulfill({json:{accepted:true,monitor:status().monitor}});});
 await page.route('**/v1/monitor/stop',async route=>{running=false;await route.fulfill({json:status().monitor});});
 await page.route('**/v1/monitor/readiness?*',route=>route.fulfill({json:{status:'unproven',ready:false,actuals:{healthy_recorded_days:0,minute_coverage_percent:0},checks:{recorded_healthy_duration:false,isolated_restore_and_replay_verified:false}}}));
 await page.route('**/v1/storage/maintain',route=>route.fulfill({json:{pruned_reports:250,status:status().storage}}));
 await page.route('**/v1/storage/backup',async route=>{backedUp=true;await route.fulfill({json:{path:'C:\\Trading\\Signal\\signal\\data\\verified.db',restore_verification:{verified:true,restored_to:'C:\\isolated-restore.sqlite3',protected_records_match:true,replays:{checked:0,remaining_unchecked:0}}}});});
 await page.route('**/v1/research/funding/reconcile',async route=>{
  assert.deepEqual(route.request().postDataJSON(),{rate_collection:{fixture:true}});
  await route.fulfill({json:{complete:false,status:'incomplete',diagnostics:[{code:'marks_missing',message:unsafe}],futures_inputs:null}});
 });
 await page.route('**/v1/research/campaigns',route=>route.fulfill({json:{items:campaignFrozen?[{campaign_id:'fixture-campaign',name:unsafe,status:'frozen',created_at:stamp,manifest_sha256:'a'.repeat(64)}]:[]}}));
 await page.route('**/v1/research/campaigns/freeze',async route=>{campaignFrozen=true;await route.fulfill({json:{campaign_id:'fixture-campaign',status:'frozen'}});});
 await page.route('**/v1/research/campaigns/fixture-campaign/run',route=>route.fulfill({json:{campaign_id:'fixture-campaign',live_ready:false,assets:{}}}));
 await page.goto('http://127.0.0.1:8861');
 await page.click('[data-tab="scanner"]');
 await page.locator('#scanPaper').selectOption('on');
 await page.locator('#scanPaperAccount').fill('baseline-v3');
 await page.click('[data-tab="operations"]');
 await page.waitForFunction(()=>document.getElementById('monitorStatus').textContent.includes('stopped'));
 assert.match(await page.locator('#healthBadge').textContent(),/Web online/);
 assert.match(await page.locator('#storageStatus').textContent(),/1 MiB/);
 assert.match(await page.locator('#storageDetails').textContent(),/Backup checked only; no isolated restore/);
 assert.equal(await page.locator('#storageWarnings img,#monitorDetails img').count(),0);
 assert.equal(await page.locator('#stopMonitorButton').isDisabled(),true);
 await page.click('#assessReadinessButton');
 await page.waitForFunction(()=>document.getElementById('readinessStatus').textContent.startsWith('UNPROVEN'));
 assert.match(await page.locator('#readinessChecks').textContent(),/Unproven \/ failed/);
 await page.click('#startMonitorButton');
 await page.waitForFunction(()=>document.getElementById('monitorStatus').textContent.includes('Monitor running'));
 assert.equal(requests.length,1);
 assert.equal(requests[0].track_paper,true);
 assert.equal(requests[0].paper_account,'baseline-v3');
 assert.equal(await page.locator('#startMonitorButton').isDisabled(),true);
 await page.click('#stopMonitorButton');
 await page.waitForFunction(()=>document.getElementById('monitorStatus').textContent.includes('Monitor stopped'));
 assert.equal(await page.locator('#stopMonitorButton').isDisabled(),true);
 await page.click('#maintainStorageButton');
 await page.waitForFunction(()=>document.getElementById('storageResult').textContent.includes('250'));
 await page.click('#backupStorageButton');
 await page.waitForFunction(()=>document.getElementById('storageResult').textContent.includes('Backup verified:'));
 assert.match(await page.locator('#storageResult').textContent(),/No pinned replays were checked/);
 await page.waitForFunction(()=>!document.getElementById('storageDetails').textContent.includes('Backup checked only'));
 assert.doesNotMatch(await page.locator('#storageDetails').textContent(),/Backup checked only/);
 assert.equal(await page.locator('#operationsError').isVisible(),false);
 await page.locator('#fundingReconcileFile').setInputFiles({name:'funding.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify({rate_collection:{fixture:true}}))});
 const fundingDownload=page.waitForEvent('download');
 await page.click('#fundingReconcileButton');
 assert.equal((await fundingDownload).suggestedFilename(),'funding-evidence-review.json');
 assert.ok((await page.locator('#fundingResult').textContent()).includes(unsafe));
 assert.equal(await page.locator('#fundingResult img').count(),0);
 await assertDetailSpacing();
 const artifacts=path.resolve('artifacts/ui');await fs.mkdir(artifacts,{recursive:true});
 await page.evaluate(()=>window.scrollTo(0,0));
 await page.screenshot({path:path.join(artifacts,'operations-desktop.png'),fullPage:true});
 await page.setViewportSize({width:390,height:844});
 await assertDetailSpacing();
 for(const [id,result]of [['maintainStorageButton','250'],['backupStorageButton','Backup verified:']]){
  const button=page.locator(`#${id}`);
  await button.scrollIntoViewIfNeeded();
  const bounds=await button.evaluate(element=>{
   const rect=element.getBoundingClientRect();
   const hit=document.elementFromPoint(rect.left+rect.width/2,rect.top+rect.height/2);
   return {id:element.id,left:rect.left,right:rect.right,viewport:innerWidth,
    visibleText:element.scrollWidth<=element.clientWidth&&element.scrollHeight<=element.clientHeight,
    clickable:!!hit&&element.contains(hit)};
  });
  assert.ok(bounds.left>=0&&bounds.right<=bounds.viewport&&bounds.visibleText&&bounds.clickable,JSON.stringify(bounds));
  await button.click();
  await page.waitForFunction(text=>document.getElementById('storageResult').textContent.includes(text),result);
 }
 await page.evaluate(()=>window.scrollTo(0,0));
 await page.screenshot({path:path.join(artifacts,'operations-mobile.png'),fullPage:true});
 const width=await page.evaluate(()=>({viewport:innerWidth,page:document.documentElement.scrollWidth,
  overflowing:Array.from(document.querySelectorAll('#tab-operations,#tab-operations *')).flatMap(element=>{
   const rect=element.getBoundingClientRect();
   return rect.width>0&&(rect.left<0||rect.right>innerWidth+1)?[{
    element:element.id||`${element.tagName.toLowerCase()}.${element.className}`,
    left:rect.left,right:rect.right,width:rect.width,text:element.textContent.slice(0,100)}]:[];
  }).slice(0,20)}));
 assert.ok(width.page<=width.viewport+1,JSON.stringify(width));
 await page.setViewportSize({width:1440,height:1100});
 await page.click('[data-tab="journal"]');
 await page.locator('#campaignSpecFile').setInputFiles({name:'campaign.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify({name:'browser fixture'}))});
 await page.click('#freezeCampaignButton');
 await page.waitForSelector('[data-campaign-run="fixture-campaign"]');
 assert.equal(await page.locator('#campaignJournal img').count(),0);
 const campaignDownload=page.waitForEvent('download');
 await page.click('[data-campaign-run="fixture-campaign"]');
 assert.equal((await campaignDownload).suggestedFilename(),'campaign-fixture-campaign.json');
 assert.match(await page.locator('#campaignResult').textContent(),/does not establish live readiness/);
 assert.deepEqual(errors,[]);
 console.log(JSON.stringify({monitorControls:'passed',storageMaintenance:'passed',backupFeedback:'passed',fundingReconciliation:'passed',campaignFreezeAndExport:'passed',escaping:'passed',mobile:'passed',pageErrors:errors}));
 await browser.close();
})().catch(error=>{console.error(error);process.exit(1);});
