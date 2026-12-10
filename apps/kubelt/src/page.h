#pragma once

// The settings page, served at "/". No external assets: the cube may be in
// setup mode with no internet. User data is only ever set via .value /
// .textContent, never innerHTML.

#include <pgmspace.h>

static const char PAGE_HTML[] PROGMEM = R"HTML(<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kublet</title>
<style>
:root{--bg:#111418;--card:#1b2027;--line:#2c333d;--fg:#e8ecf1;--mute:#8b95a3;--acc:#00e676;--err:#ff5252}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:16px}
h1{font-size:22px;margin:4px 0 2px}h2{font-size:16px;margin:0 0 10px}
.sub{color:var(--mute);font-size:13px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
label{display:block;font-size:12px;color:var(--mute);margin:8px 0 3px}
input{width:100%;padding:8px;border-radius:6px;border:1px solid var(--line);background:#0d1014;color:var(--fg);font:inherit}
input[type=color]{padding:2px;height:36px}input[type=range]{padding:0}
.row{display:grid;grid-template-columns:1fr 1fr;gap:0 12px}.row3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:0 12px}
button{padding:8px 14px;border-radius:6px;border:1px solid var(--line);background:#252c35;color:var(--fg);font:inherit;cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#002910;font-weight:600}
button.danger{color:var(--err)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px}
.live{font-size:13px;color:var(--mute);margin-left:auto}.live.err{color:var(--err)}
.msg{min-height:20px;font-size:14px;margin:8px 0}.msg.err{color:var(--err)}.msg.ok{color:var(--acc)}
.hint{font-size:12px;color:var(--mute);margin-top:6px}code{background:#0d1014;padding:1px 4px;border-radius:4px}
@media(max-width:560px){.row,.row3{grid-template-columns:1fr}}
</style></head><body><main>
<h1 id="title">Kublet</h1>
<div class="sub" id="status">loading...</div>

<div class="card" id="wifiCard">
 <h2>WiFi</h2>
 <div class="row">
  <div><label>Network (SSID)</label><input id="ssid" list="nets" autocomplete="off"><datalist id="nets"></datalist></div>
  <div><label>Password</label><input id="pw" type="password" placeholder="unchanged if empty"></div>
 </div>
 <div class="bar"><button id="scan">Scan</button><button id="saveWifi">Save WiFi &amp; restart</button></div>
 <div class="msg" id="wifiMsg"></div>
</div>

<div class="card">
 <h2>Cube</h2>
 <div class="row3">
  <div><label>Name (hostname kublet-&lt;name&gt;.local)</label><input id="name" maxlength="24"></div>
  <div><label>Rotate every (s, 0 = button only)</label><input id="rotate" type="number" min="0" max="3600"></div>
  <div><label>Brightness</label><input id="brightness" type="range" min="10" max="255"></div>
 </div>
</div>

<div id="screens"></div>
<div class="bar">
 <button id="add">+ Add screen</button>
 <button class="primary" id="save">Save</button>
 <button id="restart">Restart cube</button>
</div>
<div class="msg" id="msg"></div>
<div class="card hint">
 Each screen polls a URL that returns JSON. Suggested shape:
 <code>{"value": 21.4, "unit": "°C", "history": [20.9, 21.0, 21.4]}</code><br>
 Paths are dotted: <code>value</code>, <code>data.temp</code>, <code>items.0.v</code>, <code>items.-1.v</code> (last).
 Without a history path the cube keeps the last 60 readings itself.
 Home Assistant: URL <code>http://ha:8123/api/states/sensor.x</code>, value path <code>state</code>,
 Authorization <code>Bearer &lt;long-lived token&gt;</code>.
</div>
</main>
<template id="tpl"><div class="card">
 <h2 class="h"></h2>
 <div class="row">
  <div><label>Title</label><input data-k="title" maxlength="40"></div>
  <div><label>URL</label><input data-k="url" placeholder="http://192.168.1.10:8198/api/metric/demo"></div>
 </div>
 <div class="row">
  <div><label>Value path</label><input data-k="valuePath" placeholder="value"></div>
  <div><label>History path (optional)</label><input data-k="historyPath" placeholder="history"></div>
 </div>
 <label>Authorization header (optional)</label><input data-k="auth" placeholder="Bearer ...">
 <div class="row3">
  <div><label>Unit (empty = from data)</label><input data-k="unit" maxlength="12"></div>
  <div><label>Decimals</label><input data-k="decimals" type="number" min="0" max="4"></div>
  <div><label>Refresh (s)</label><input data-k="every" type="number" min="5" max="86400"></div>
 </div>
 <label>Color</label><input data-k="color" type="color">
 <div class="bar">
  <button data-a="test">Test</button><button data-a="up">Move up</button><button class="danger" data-a="del">Remove</button>
  <span class="live"></span>
 </div>
 <div class="msg"></div>
</div></template>
<script>
const $=id=>document.getElementById(id);
let S={name:'',rotate:10,brightness:200,screens:[]},ST={};
const NUM=['decimals','every'];
function blank(){return{title:'',url:'',auth:'',valuePath:'value',historyPath:'',unit:'',decimals:1,every:60,color:'#00e676'}}
function msg(el,t,ok){el.textContent=t;el.className='msg '+(ok===undefined?'':ok?'ok':'err')}
async function api(path,body){
 const r=await fetch(path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const j=await r.json().catch(()=>({ok:false,error:'HTTP '+r.status}));
 if(!r.ok&&j.ok===undefined)j.ok=false;return j}
function draw(){
 const box=$('screens');box.textContent='';
 S.screens.forEach((sc,i)=>{
  const n=$('tpl').content.firstElementChild.cloneNode(true);
  n.querySelector('.h').textContent='Screen '+(i+1);
  n.querySelectorAll('[data-k]').forEach(inp=>{
   const k=inp.dataset.k;inp.value=sc[k]??'';
   inp.oninput=()=>{sc[k]=NUM.includes(k)?Number(inp.value):inp.value}});
  n.querySelector('[data-a=del]').onclick=()=>{S.screens.splice(i,1);draw()};
  n.querySelector('[data-a=up]').onclick=()=>{if(i>0){[S.screens[i-1],S.screens[i]]=[S.screens[i],S.screens[i-1]];draw()}};
  n.querySelector('[data-a=test]').onclick=async()=>{
   const m=n.querySelector('.msg');msg(m,'fetching...');
   const r=await api('/api/test',sc);
   r.ok?msg(m,'OK: value '+r.value+(r.unit?' '+r.unit:'')+', '+r.points+' chart point(s)',true):msg(m,r.error||'failed',false)};
  n.dataset.i=i;box.appendChild(n)});
 live()}
function live(){
 document.querySelectorAll('#screens .card').forEach(c=>{
  const s=(ST.screens||[])[c.dataset.i],el=c.querySelector('.live');if(!s){el.textContent='';return}
  el.className='live'+(s.error?' err':'');
  el.textContent=s.error?s.error:s.age<0?'no data yet':'now '+(+s.value).toFixed(2)+' ('+s.age+'s ago, '+s.points+' pts)'})}
async function status(){
 try{ST=await api('/api/status');
  $('title').textContent='Kublet · '+ST.name;
  $('status').textContent=ST.mode==='setup'
   ?'Setup mode: hotspot '+ST.ap+'. Enter your WiFi below.'
   :ST.hostname+' · '+ST.ip+' · '+ST.ssid+' ('+ST.rssi+' dBm) · up '+Math.round(ST.uptime/60)+' min · v'+ST.version;
  if(ST.mode==='setup'){$('wifiCard').style.borderColor='var(--acc)'}else if(!$('ssid').value){$('ssid').value=ST.ssid||''}
  live()}catch(e){$('status').textContent='cube not reachable'}}
async function load(){
 S=await api('/api/settings');
 $('name').value=S.name;$('rotate').value=S.rotate;$('brightness').value=S.brightness;draw()}
$('name').oninput=e=>S.name=e.target.value;
$('rotate').oninput=e=>S.rotate=Number(e.target.value);
$('brightness').oninput=e=>S.brightness=Number(e.target.value);
$('add').onclick=()=>{if(S.screens.length>=6){msg($('msg'),'At most 6 screens',false);return}S.screens.push(blank());draw()};
$('save').onclick=async()=>{
 msg($('msg'),'saving...');const r=await api('/api/settings',S);
 if(!r.ok){msg($('msg'),r.error,false);return}
 if(r.restart){msg($('msg'),'Saved. Restarting as '+r.hostname+' ...',true);setTimeout(()=>location.href='http://'+r.hostname+'/',8000)}
 else{msg($('msg'),'Saved.',true);setTimeout(status,1500)}};
$('restart').onclick=async()=>{await api('/api/restart',{});msg($('msg'),'Restarting...',true)};
$('scan').onclick=async()=>{
 msg($('wifiMsg'),'scanning...');const nets=await api('/api/scan');const dl=$('nets');dl.textContent='';
 (Array.isArray(nets)?nets:[]).forEach(n=>{const o=document.createElement('option');o.value=n.ssid;o.label=n.rssi+' dBm';dl.appendChild(o)});
 msg($('wifiMsg'),(dl.children.length)+' network(s) found, pick one in the SSID field',true)};
$('saveWifi').onclick=async()=>{
 const r=await api('/api/wifi',{ssid:$('ssid').value,pw:$('pw').value});
 r.ok?msg($('wifiMsg'),'Saved. The cube restarts and joins '+$('ssid').value+'.',true):msg($('wifiMsg'),r.error,false)};
load().then(status);setInterval(status,5000);
</script></body></html>)HTML";
